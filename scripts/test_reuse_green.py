"""Tests for scripts/reuse_green.py, reuse-green.yml and ready.yml's reuse inputs (T356). A fake gh answers with
recorded API shapes."""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

import ready
import reuse_green as rg

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/reuse-green.yml").read_text(encoding="utf-8"))
READY = yaml.safe_load((ROOT / ".github/workflows/ready.yml").read_text(encoding="utf-8"))
REPO = "OnePeek/backend-service"
WF = ".github/workflows/checks.yml"
TREE = "a" * 40
OTHER_TREE = "b" * 40
DEV_SHA = "c" * 40       # the dev commit (a push), also the release PR's head
MERGE_SHA = "d" * 40     # the release PR's merge ref (github.sha on the pull request)
PR_HEAD = "e" * 40       # a dev PR's head
JOBS_GREEN = [{"name": "fast / fast", "conclusion": "success"}, {"name": "tests (1)", "conclusion": "success"},
              {"name": "tests (2)", "conclusion": "success"}, {"name": "coverage", "conclusion": "success"},
              {"name": "ci / ready", "conclusion": "success"}]


def run_rec(run_id, conclusion="success", created="2026-12-14T10:00:00Z", sha=DEV_SHA, event="push"):
    return {"id": run_id, "head_sha": sha, "event": event, "status": "completed", "conclusion": conclusion,
            "path": WF, "created_at": created, "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}"}


class FakeGh:
    """Answers gh calls from recorded data: runs, jobs per run, commit trees, pulls per commit, artifacts per run."""

    def __init__(self, runs=None, jobs=None, trees=None, pulls=None, artifacts=None, records=None, fail=None):
        self.runs = runs or []
        self.jobs = jobs or {}
        self.trees = trees or {}
        self.pulls = pulls or {}
        self.artifacts = artifacts or {}
        self.records = records or {}
        self.fail = fail
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        path = args[-1] if args[0] == "api" and "--jq" not in args else args[args.index("--jq") - 1] if "--jq" in args else ""
        if self.fail and self.fail in path:
            raise rg.GhError(f"gh api {path} failed: HTTP 502")
        if m := re.fullmatch(rf"repos/{REPO}/actions/workflows/checks\.yml/runs\?(.*)", path):
            q = dict(p.split("=", 1) for p in m.group(1).split("&"))
            runs = [r for r in self.runs if r["head_sha"] == q["head_sha"] and r["event"] == q["event"]]
            return json.dumps({"total_count": len(runs), "workflow_runs": runs})
        if m := re.fullmatch(rf"repos/{REPO}/actions/runs/(\d+)/jobs\?.*", path):
            return "".join(json.dumps(j) + "\n" for j in self.jobs.get(int(m.group(1)), []))
        if m := re.fullmatch(rf"repos/{REPO}/actions/runs/(\d+)/artifacts\?.*", path):
            return json.dumps({"artifacts": self.artifacts.get(int(m.group(1)), [])})
        if m := re.fullmatch(rf"repos/{REPO}/git/commits/([0-9a-f]+)", path):
            return json.dumps({"sha": m.group(1), "tree": {"sha": self.trees[m.group(1)]}})
        if m := re.fullmatch(rf"repos/{REPO}/commits/([0-9a-f]+)/pulls\?.*", path):
            return json.dumps(self.pulls.get(m.group(1), []))
        raise AssertionError(f"unexpected gh call {args}")

    def download(self, repo, run_id, dest):
        text = self.records.get(run_id)
        if text is not None:
            pathlib.Path(dest, rg.RECORD_FILE).write_text(text, encoding="ascii")


def env(**over):
    base = {"TREE": TREE, "REPO": REPO, "WORKFLOW_REF": f"{REPO}/{WF}@refs/pull/9/merge", "GATES": "tests,coverage",
            "SOURCE_EVENT": "push", "SOURCE_BRANCH": "dev", "SHA": MERGE_SHA, "PR_HEAD_SHA": DEV_SHA, "RUN_ID": "999"}
    base.update(over)
    return base


def full(fake, **over):
    """rg.run's whole answer: (exit code, reused, source_green, url, line)."""
    with mock.patch.object(rg, "gh", fake), mock.patch.object(rg, "download", fake.download):
        return rg.run(env(**over))


def decide(fake, **over):
    code, reused, green, url, line = full(fake, **over)
    assert not (reused and green), line  # never both, in any test here
    return code, reused, url, line


class PushSource(unittest.TestCase):
    """A release pull request reusing the dev push run (source_event push)."""

    def fake(self, conclusion="success", tree=TREE, jobs=None, runs=None):
        return FakeGh(runs=runs or [run_rec(11, conclusion)], jobs={11: JOBS_GREEN if jobs is None else jobs},
                      trees={DEV_SHA: tree})

    def test_same_tree_green_is_reused(self):
        code, reused, url, line = decide(self.fake())
        self.assertEqual((code, reused), (0, True), line)
        self.assertTrue(url.endswith("/runs/11"))
        self.assertIn("reused", line)

    def test_different_tree_is_not_reused(self):
        code, reused, _, line = decide(self.fake(tree=OTHER_TREE))
        self.assertEqual((code, reused), (0, False))
        self.assertIn("different tree", line)

    def test_failed_and_cancelled_sources_are_not_reused(self):
        for conclusion in ("failure", "cancelled", "timed_out", "skipped", None):
            code, reused, _, line = decide(self.fake(conclusion=conclusion))
            self.assertEqual((code, reused), (0, False), conclusion)
            self.assertIn("concluded", line)

    def test_a_skipped_or_failed_gate_job_is_not_reused(self):
        for result in ("skipped", "failure", "cancelled"):
            jobs = [dict(j) for j in JOBS_GREEN]
            jobs[2]["conclusion"] = result
            code, reused, _, line = decide(self.fake(jobs=jobs))
            self.assertEqual((code, reused), (0, False), result)
            self.assertIn("tests (2)", line)

    def test_a_gate_with_no_job_is_not_reused(self):
        code, reused, _, line = decide(self.fake(), GATES="tests,e2e")
        self.assertFalse(reused)
        self.assertIn("'e2e' has no job", line)

    def test_gate_matches_reusable_and_matrix_names_only(self):
        self.assertTrue(rg.matches("fast / fast", "fast"))
        self.assertTrue(rg.matches("tests (3)", "tests"))
        self.assertTrue(rg.matches("tests", "tests"))
        self.assertFalse(rg.matches("tests-slow", "tests"))
        self.assertFalse(rg.matches("fastest / x", "fast"))

    def test_no_source_run_is_not_reused(self):
        code, reused, url, line = decide(FakeGh(trees={DEV_SHA: TREE}))
        self.assertEqual((code, reused, url), (0, False, ""))
        self.assertIn("no completed push run", line)

    def test_two_runs_at_one_sha_newest_wins(self):
        older_green = run_rec(11, "success", "2026-12-14T09:00:00Z")
        newer_red = run_rec(12, "failure", "2026-12-14T10:00:00Z")
        fake = FakeGh(runs=[older_green, newer_red], jobs={11: JOBS_GREEN, 12: JOBS_GREEN}, trees={DEV_SHA: TREE})
        code, reused, url, _ = decide(fake)
        self.assertEqual((reused, url.rsplit("/", 1)[1]), (False, "12"))
        fake = FakeGh(runs=[run_rec(12, "failure", "2026-12-14T09:00:00Z"), run_rec(13, "success", "2026-12-14T10:00:00Z")],
                      jobs={13: JOBS_GREEN}, trees={DEV_SHA: TREE})
        code, reused, url, _ = decide(fake)
        self.assertEqual((reused, url.rsplit("/", 1)[1]), (True, "13"))

    def test_this_run_is_never_its_own_source(self):
        code, reused, _, _ = decide(self.fake(runs=[run_rec(999)]))
        self.assertFalse(reused)

    def test_without_a_pull_request_the_run_sha_is_the_source(self):  # workflow_dispatch on the dev head
        code, reused, _, line = decide(self.fake(), SHA=DEV_SHA, PR_HEAD_SHA="")
        self.assertTrue(reused, line)

    def test_a_failed_read_is_not_reused_and_does_not_fail_the_job(self):
        fake = self.fake()
        fake.fail = "/jobs"
        code, reused, _, line = decide(fake)
        self.assertEqual((code, reused), (0, False))
        self.assertIn("a read failed", line)

    def test_the_push_query_names_the_branch(self):
        fake = self.fake()
        decide(fake)
        runs_call = next(c for c in fake.calls if "/runs?" in c[-1])
        self.assertIn("&branch=dev", runs_call[-1])
        self.assertIn("status=completed", runs_call[-1])


class PullRequestSource(unittest.TestCase):
    """A dev push reusing the merged pull request's run (source_event pull_request): the tested-tree record."""

    def fake(self, record=f"{TREE} {WF} 1\n", artifacts=None, pulls=None):
        pr = {"number": 9, "merged_at": "2026-12-14T10:00:00Z", "base": {"ref": "dev"}, "head": {"sha": PR_HEAD},
              "merge_commit_sha": DEV_SHA}
        return FakeGh(runs=[run_rec(21, sha=PR_HEAD, event="pull_request")], jobs={21: JOBS_GREEN},
                      pulls={DEV_SHA: [pr] if pulls is None else pulls},
                      artifacts={21: [{"name": "tested-tree", "expired": False}] if artifacts is None else artifacts},
                      records={21: record})

    def push(self, fake, **over):
        return decide(fake, **{"SOURCE_EVENT": "pull_request", "SHA": DEV_SHA, "PR_HEAD_SHA": "",
                               "WORKFLOW_REF": f"{REPO}/{WF}@refs/heads/dev", **over})

    def test_same_tree_green_is_reused(self):
        code, reused, url, line = self.push(self.fake())
        self.assertEqual((code, reused), (0, True), line)
        self.assertTrue(url.endswith("/runs/21"))

    def test_different_tree_is_not_reused(self):
        code, reused, _, line = self.push(self.fake(record=f"{OTHER_TREE} {WF} 1\n"))
        self.assertFalse(reused)
        self.assertIn("different tree", line)

    def test_artifact_missing_or_expired_is_not_reused(self):
        for arts in ([], [{"name": "tested-tree", "expired": True}]):
            code, reused, _, line = self.push(self.fake(artifacts=arts))
            self.assertEqual((code, reused), (0, False))
            self.assertIn("no tested-tree record", line)
        code, reused, _, line = self.push(self.fake(record=None))
        self.assertFalse(reused)
        self.assertIn("cannot be read", line)

    def test_malformed_or_foreign_records_are_not_reused(self):
        for record, why in ((f"{TREE}\n", "not `<tree>"), ("zz " + WF + " 1", "not `<tree>"),
                            (f"{TREE} .github/workflows/e2e.yml 1", "e2e.yml"), (f"{TREE} {WF} 2", "version changed")):
            code, reused, _, line = self.push(self.fake(record=record), GATE_VERSION="1")
            self.assertFalse(reused, record)
            self.assertIn(why, line)

    def test_no_merged_pull_request_is_not_reused(self):
        unmerged = {"merged_at": None, "base": {"ref": "dev"}, "head": {"sha": PR_HEAD}, "merge_commit_sha": DEV_SHA}
        other_base = {"merged_at": "x", "base": {"ref": "release"}, "head": {"sha": PR_HEAD}, "merge_commit_sha": DEV_SHA}
        for pulls in ([], [unmerged], [other_base]):
            code, reused, _, line = self.push(self.fake(pulls=pulls))
            self.assertFalse(reused)
            self.assertIn("no pull request merged into dev", line)


class SourceGreen(unittest.TestCase):
    """T411: source_green is true only for a green source run at the pull request's final head that tested another tree."""

    fake = PullRequestSource.fake

    def green(self, fake, **over):
        code, reused, green, _, line = full(fake, **{"SOURCE_EVENT": "pull_request", "SHA": DEV_SHA, "PR_HEAD_SHA": "",
                                                     "WORKFLOW_REF": f"{REPO}/{WF}@refs/heads/dev", **over})
        self.assertEqual(code, 0, line)
        self.assertFalse(reused and green, line)
        return green, line

    def other(self, **over):
        return self.fake(record=f"{OTHER_TREE} {WF} 1\n", **over)

    def test_green_at_the_final_head_with_another_tree(self):
        green, line = self.green(self.other())
        self.assertTrue(green, line)
        self.assertIn("different tree", line)
        self.assertIn("source_green", line)
        self.assertEqual(len(line.splitlines()), 1)

    def test_the_same_tree_is_reused_not_source_green(self):
        self.assertFalse(self.green(self.fake())[0])

    def test_a_red_cancelled_or_missing_run_is_not(self):
        for conclusion in ("failure", "cancelled", "timed_out", "skipped", None):
            fake = self.other()
            fake.runs = [run_rec(21, conclusion, sha=PR_HEAD, event="pull_request")]
            self.assertFalse(self.green(fake)[0], conclusion)
        fake = self.other()
        fake.runs = [run_rec(21, sha=OTHER_TREE, event="pull_request")]  # green, but not at the final head
        self.assertFalse(self.green(fake)[0])
        self.assertFalse(self.green(self.other(pulls=[]))[0])

    def test_a_gate_that_did_not_pass_is_not(self):
        for result in ("skipped", "failure", "cancelled"):
            fake = self.other()
            fake.jobs = {21: [{**j, "conclusion": result} if j["name"] == "coverage" else j for j in JOBS_GREEN]}
            self.assertFalse(self.green(fake)[0], result)

    def test_a_tree_that_was_not_read_is_not_another_tree(self):
        for fake in (self.other(artifacts=[]), self.other(artifacts=[{"name": "tested-tree", "expired": True}]),
                     self.fake(record=None), self.fake(record="junk\n"),
                     self.fake(record=f"{OTHER_TREE} .github/workflows/e2e.yml 1\n")):
            self.assertFalse(self.green(fake)[0])
        self.assertFalse(self.green(self.other(), GATE_VERSION="2")[0])

    def test_any_failed_read_is_false(self):
        for path in ("/pulls", "/runs?", "/jobs", "/artifacts"):
            fake = self.other()
            fake.fail = path
            green, line = self.green(fake)
            self.assertFalse(green, path)
            self.assertIn("a read failed", line, path)

    def test_a_named_artifact_must_be_live(self):
        tree, unit = {"name": "tested-tree", "expired": False}, {"name": "coverage-unit", "expired": False}
        self.assertTrue(self.green(self.other(artifacts=[tree, unit]), ARTIFACTS="coverage-unit")[0])
        for arts in ([tree], [tree, {**unit, "expired": True}]):
            green, line = self.green(self.other(artifacts=arts), ARTIFACTS="coverage-unit")
            self.assertFalse(green, line)
            self.assertIn("no artifact coverage-unit", line)

    def test_main_writes_it_and_no_run_id(self):
        fake = FakeGh(runs=[run_rec(11)], jobs={11: JOBS_GREEN}, trees={DEV_SHA: OTHER_TREE})
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d, "out")
            with mock.patch.dict(os.environ, {**env(), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": ""}), \
                    mock.patch.object(rg, "gh", fake), mock.patch("builtins.print"):
                self.assertEqual(rg.main(), 0)
            self.assertEqual(out.read_text(), "reused=false\nsource_green=true\n"
                             f"source_run=https://github.com/{REPO}/actions/runs/11\nsource_run_id=\n")


class Artifacts(unittest.TestCase):
    """S11: a dev push passes the reused pull request run's artifacts on (backend unit coverage data)."""

    def fake(self, arts):
        return FakeGh(runs=[run_rec(11)], jobs={11: JOBS_GREEN}, trees={DEV_SHA: TREE}, artifacts={11: arts})

    def test_live_artifacts_are_passed_on(self):
        arts = [{"name": "coverage-unit", "expired": False}, {"name": "sbom", "expired": False}]
        code, reused, url, line = decide(self.fake(arts), ARTIFACTS="coverage-unit, sbom")
        self.assertEqual((code, reused), (0, True), line)
        self.assertIn("artifacts coverage-unit, sbom passed on", line)

    def test_a_missing_or_expired_artifact_is_not_reused(self):
        for arts in ([], [{"name": "coverage-unit", "expired": True}], [{"name": "coverage-unit-x", "expired": False}]):
            code, reused, _, line = decide(self.fake(arts), ARTIFACTS="coverage-unit")
            self.assertEqual((code, reused), (0, False), arts)
            self.assertIn("no artifact coverage-unit", line)

    def test_no_artifacts_named_reads_none(self):
        fake = self.fake([])
        self.assertTrue(decide(fake)[1])
        self.assertFalse([c for c in fake.calls if "artifacts?name=" in c[-1]])

    def test_bad_artifact_name_fails_the_job(self):
        code, reused, _, line = decide(self.fake([]), ARTIFACTS="../x")
        self.assertEqual((code, reused), (1, False))
        self.assertIn("not an artifact name", line)

    def test_source_run_id_only_when_reused(self):
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d, "out")
            fake = FakeGh(runs=[run_rec(11, "failure")], jobs={11: JOBS_GREEN}, trees={DEV_SHA: TREE})
            with mock.patch.dict(os.environ, {**env(), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": ""}), \
                    mock.patch.object(rg, "gh", fake), mock.patch("builtins.print"):
                rg.main()
            self.assertIn("reused=false\n", out.read_text())
            self.assertTrue(out.read_text().endswith("source_run_id=\n"))


class SourceWorkflow(unittest.TestCase):
    """Decision 1496: source_workflow names another workflow file of the same repository as the source (a design-system
    prerelease.yml on push to dev reusing checks.yml's pull request run); empty keeps the caller's own file."""

    PRERELEASE = f"{REPO}/.github/workflows/prerelease.yml@refs/heads/dev"
    fake = PullRequestSource.fake  # the same recorded pull request run, without re-running those tests here
    push = PullRequestSource.push

    def test_default_is_the_callers_own_workflow(self):
        self.assertEqual(rg.parse_inputs(env())["workflow"], WF)
        self.assertEqual(rg.parse_inputs(env(WORKFLOW_REF=self.PRERELEASE))["workflow"], ".github/workflows/prerelease.yml")
        self.assertEqual(rg.parse_inputs(env(WORKFLOW_REF=self.PRERELEASE, SOURCE_WORKFLOW=" "))["workflow"],
                         ".github/workflows/prerelease.yml")

    def test_named_workflow_is_the_source(self):
        fake = self.fake()
        code, reused, url, line = self.push(fake, WORKFLOW_REF=self.PRERELEASE, SOURCE_WORKFLOW="checks.yml")
        self.assertEqual((code, reused), (0, True), line)
        self.assertTrue(url.endswith("/runs/21"))
        self.assertTrue(any("actions/workflows/checks.yml/runs?" in " ".join(c) for c in fake.calls), fake.calls)

    def test_the_other_rules_still_hold_for_a_named_source(self):
        over = {"WORKFLOW_REF": self.PRERELEASE, "SOURCE_WORKFLOW": "checks.yml"}
        for fake in (self.fake(record=f"{OTHER_TREE} {WF} 1\n"),  # another tree
                     self.fake(record=f"{TREE} .github/workflows/prerelease.yml 1\n"),  # a record for another file
                     self.fake(artifacts=[])):  # no tested-tree record
            code, reused, _, line = self.push(fake, **over)
            self.assertEqual((code, reused), (0, False), line)

    def test_bad_names_fail_the_job(self):
        for bad in ("../checks.yml", ".github/workflows/checks.yml", "OnePeek/other/checks.yml", "checks", "checks.sh",
                    ".checks.yml", "a..yml", "checks.yml@main", "checks yml.yml", "check$.yml", "c" * 120 + ".yml"):
            code, reused, _, line = decide(FakeGh(), SOURCE_WORKFLOW=bad)
            self.assertEqual((code, reused), (1, False), bad)
            self.assertIn("source_workflow", line, bad)


class Inputs(unittest.TestCase):
    def test_bad_inputs_fail_the_job(self):
        for key, value in (("TREE", "x"), ("REPO", "../x"), ("WORKFLOW_REF", "nope"), ("GATES", " , "),
                           ("GATES", "tests;rm"), ("SOURCE_EVENT", "schedule"), ("SOURCE_BRANCH", "a..b"),
                           ("GATE_VERSION", "1 2"), ("SHA", ""), ("PR_HEAD_SHA", "abc"), ("RUN_ID", "1x")):
            code, reused, _, line = decide(FakeGh(), **{key: value})
            self.assertEqual((code, reused), (1, False), key)
            self.assertIn("bad input", line)

    def test_main_writes_outputs_and_one_summary_line(self):
        fake = FakeGh(runs=[run_rec(11)], jobs={11: JOBS_GREEN}, trees={DEV_SHA: TREE})
        with tempfile.TemporaryDirectory() as d:
            out, summary = pathlib.Path(d, "out"), pathlib.Path(d, "sum")
            with mock.patch.dict(os.environ, {**env(), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}), \
                    mock.patch.object(rg, "gh", fake), mock.patch("builtins.print"):
                self.assertEqual(rg.main(), 0)
            self.assertEqual(out.read_text(), f"reused=true\nsource_green=false\nsource_run=https://github.com/{REPO}/actions/runs/11\nsource_run_id=11\n")
            self.assertEqual(len(summary.read_text().splitlines()), 1)


class ReuseWorkflow(unittest.TestCase):
    def test_inputs_outputs_and_runner(self):
        call = WORKFLOW[True]["workflow_call"]
        self.assertEqual(sorted(call["inputs"]),
                         ["artifacts", "gate_version", "gates", "runner", "source_branch", "source_event",
                          "source_workflow"])
        self.assertEqual(call["inputs"]["artifacts"]["default"], "")
        self.assertEqual(call["inputs"]["source_workflow"]["default"], "")
        self.assertTrue(call["inputs"]["gates"]["required"])
        self.assertTrue(call["inputs"]["source_event"]["required"])
        self.assertEqual(call["inputs"]["source_branch"]["default"], "dev")
        self.assertEqual(sorted(call["outputs"]), ["reused", "source_green", "source_run", "source_run_id"])
        job = WORKFLOW["jobs"]["reuse"]
        self.assertEqual(job["runs-on"], "${{ inputs.runner == 'public-hosted' && 'ubuntu-latest' || inputs.runner == "
                                         "'canary' && 'onepeek-arm64-canary' || 'onepeek-arm64-small' }}")
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read", "pull-requests": "read"})
        for name in ("reused", "source_green"):
            self.assertEqual(job["outputs"][name], "${{ steps.reuse.outputs.%s || 'false' }}" % name)
            self.assertEqual(call["outputs"][name]["value"], "${{ jobs.reuse.outputs.%s }}" % name)

    def test_values_come_in_through_env_and_the_script_runs_at_the_pin(self):
        steps = WORKFLOW["jobs"]["reuse"]["steps"]
        step = next(s for s in steps if s.get("id") == "reuse")
        self.assertNotIn("${{", step["run"])
        self.assertIn("python3 -I _shared/scripts/reuse_green.py", step["run"])
        self.assertIn("git rev-parse 'HEAD^{tree}'", step["run"])
        self.assertEqual(step["env"]["PR_HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertEqual(step["env"]["ARTIFACTS"], "${{ inputs.artifacts }}")
        self.assertEqual(step["env"]["SOURCE_WORKFLOW"], "${{ inputs.source_workflow }}")
        self.assertEqual(steps[2]["with"]["ref"], "${{ steps.version.outputs.sha }}")


class ReadyReuse(unittest.TestCase):
    """ready.yml: reuse_skippable joins skippable only when reused is 'true'; tested_tree uploads the record."""

    def steps(self):
        return READY["jobs"]["ready"]["steps"]

    def test_skippable_expression(self):
        step = next(s for s in self.steps() if "ready.py" in s.get("run", ""))
        self.assertEqual(step["env"]["SKIPPABLE"], "${{ inputs.reused == 'true' && format('{0} {1}', inputs.skippable, "
                                                   "inputs.reuse_skippable) || inputs.skippable }}")

    def test_ready_passes_a_reuse_skipped_gate_only_when_listed(self):
        self.assertTrue(ready.verdict({"reuse": "success", "tests": "skipped"}, {"tests"})[1][2])
        self.assertFalse(ready.verdict({"reuse": "success", "tests": "skipped"}, set())[1][2])

    def test_tested_tree_record_and_upload(self):
        names = [s.get("name", "") for s in self.steps()]
        record = next(s for s in self.steps() if s.get("name") == "Record the tested tree (tested_tree set)")
        upload = next(s for s in self.steps() if s.get("name") == "Upload the tested tree (tested_tree set)")
        self.assertLess(names.index(record["name"]), names.index(upload["name"]))
        self.assertGreater(names.index(record["name"]),
                           next(i for i, s in enumerate(self.steps()) if "ready.py" in s.get("run", "")))
        self.assertEqual(upload["with"]["name"], "tested-tree")
        self.assertEqual(upload["with"]["retention-days"], 30)
        self.assertEqual(record["if"], "${{ inputs.tested_tree != '' }}")
        self.assertNotIn("${{", record["run"])

    def test_record_line_shape(self):
        """Run the record step's shell in a scratch git repo: `<tree> <workflow file> <version>`."""
        record = next(s for s in self.steps() if s.get("name") == "Record the tested tree (tested_tree set)")
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
            base = {"PATH": os.environ["PATH"], "RUNNER_TEMP": d, "WORKFLOW_REF": f"{REPO}/{WF}@refs/pull/7/merge"}
            done = subprocess.run(["bash", "-e", "-c", record["run"]], cwd=d, env={**base, "VERSION": "1"},
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            tree = subprocess.run(["git", "-C", d, "rev-parse", "HEAD^{tree}"], capture_output=True, text=True).stdout.strip()
            self.assertEqual(pathlib.Path(d, "tested-tree", "tested-tree.txt").read_text(), f"{tree} {WF} 1\n")
            bad = subprocess.run(["bash", "-e", "-c", record["run"]], cwd=d, env={**base, "VERSION": "1 2"},
                                 capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            pathlib.Path(d, "tested-tree", "tested-tree.txt").unlink()
            empty = subprocess.run(["bash", "-e", "-c", record["run"]], cwd=d, env={**base, "VERSION": ""},
                                   capture_output=True, text=True)
            self.assertEqual(empty.returncode, 0, empty.stderr)  # a runner that ignores the step's if: records nothing
            self.assertFalse(pathlib.Path(d, "tested-tree", "tested-tree.txt").exists())


if __name__ == "__main__":
    unittest.main()
