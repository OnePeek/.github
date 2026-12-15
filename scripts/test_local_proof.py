"""Tests for scripts/local_proof.py and actions/local-proof (T356 Contract 2). A fake gh answers with recorded API
shapes (commit statuses, compare); the workflows are real files in a temporary checkout."""
from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

import yaml

import local_proof as lp

ROOT = pathlib.Path(__file__).resolve().parents[1]
ACTION = yaml.safe_load((ROOT / "actions/local-proof/action.yml").read_text(encoding="utf-8"))
REPO = "OnePeek/backend-service"
LOGIN = "onepeek-pusher[bot]"
HEAD = "e" * 40
TREE = "a" * 40
OTHER_TREE = "b" * 40

# A workflow whose `local` job hash was computed by Vanguard's own gates_hash (vanguard/ci/local_ci.py, T348) on
# 2026-12-15: a comment, a float, a date and non-ASCII text, so any drift in parsing or serialising shows here.
CHECKS = """name: checks
on:
  pull_request:
    branches: [dev]
jobs:
  local:
    # a comment never changes the hash
    runs-on: onepeek-arm64-small
    timeout-minutes: 10
    env:
      PY: 3.12
      NOTE: "café ✓"
      WHEN: 2026-12-15
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - run: ruff check .
  tests:
    runs-on: onepeek-arm64
    steps:
      - run: pytest
"""
VANGUARD_HASH = "b67b7075690b68bb393fc688c2dded621c49b2973cabb1e4aa0ef9db79158e93"


def status(state="success", login=LOGIN, tree=TREE, gates=VANGUARD_HASH, created="2026-12-15T10:00:00Z", sid=1,
           context=lp.CONTEXT, description=None):
    return {"id": sid, "state": state, "context": context, "created_at": created, "creator": {"login": login},
            "description": description if description is not None else f"tree={tree} gates={gates} v1"}


class FakeGh:
    def __init__(self, statuses=None, compare="ahead", fail=None):
        self.statuses = statuses if statuses is not None else [status()]
        self.compare = compare
        self.fail = fail
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        path = args[-1]
        if self.fail and self.fail in path:
            raise lp.GhError(f"gh api {path} failed: HTTP 502")
        if re.fullmatch(rf"repos/{re.escape(REPO)}/commits/{HEAD}/statuses\?per_page=100", path):
            return json.dumps(self.statuses)
        if path == f"repos/{REPO}/compare/dev...{HEAD}":
            return json.dumps({"status": self.compare, "behind_by": 0 if self.compare in ("ahead", "identical") else 3})
        raise AssertionError(f"unexpected gh call {args}")


class Checkout:
    """A temporary checkout holding the given workflow files."""

    def __init__(self, files=None):
        self.files = {"checks.yml": CHECKS} if files is None else files

    def __enter__(self):
        self.dir = tempfile.TemporaryDirectory()
        wf = pathlib.Path(self.dir.name, ".github/workflows")
        wf.mkdir(parents=True)
        for name, text in self.files.items():
            (wf / name).write_text(text, encoding="utf-8")
        return self.dir.name

    def __exit__(self, *exc):
        self.dir.cleanup()


def env(workspace, **over):
    base = {"REPO": REPO, "LOGIN": LOGIN, "JOB": "local", "BASE": "dev", "HEAD_SHA": HEAD, "WORKSPACE": workspace}
    base.update(over)
    return base


def decide(fake, files=None, tree=TREE, **over):
    with Checkout(files) as ws, mock.patch.object(lp, "gh", fake), mock.patch.object(lp, "git_tree", lambda _: tree):
        return lp.run(env(ws, **over))


class Trust(unittest.TestCase):
    def test_trusted(self):
        code, trusted, line = decide(FakeGh())
        self.assertEqual((code, trusted), (0, True), line)
        self.assertIn("trusted, skipping", line)

    def test_identical_to_dev_is_trusted(self):
        self.assertTrue(decide(FakeGh(compare="identical"))[1])

    def test_wrong_login(self):
        for login in ("someone", "github-actions[bot]", ""):
            code, trusted, line = decide(FakeGh([status(login=login)]))
            self.assertEqual((code, trusted), (0, False), login)
            self.assertIn("posted by", line)

    def test_missing_creator(self):
        row = status()
        del row["creator"]
        self.assertFalse(decide(FakeGh([row]))[1])

    def test_other_tree(self):
        code, trusted, line = decide(FakeGh([status(tree=OTHER_TREE)]))
        self.assertEqual((code, trusted), (0, False))
        self.assertIn("this checkout is", line)
        self.assertFalse(decide(FakeGh(), tree=OTHER_TREE)[1])

    def test_other_gate_hash(self):
        code, trusted, line = decide(FakeGh([status(gates="f" * 64)]))
        self.assertEqual((code, trusted), (0, False))
        self.assertIn("changed since the laptop ran it", line)

    def test_a_changed_job_changes_the_hash_but_a_comment_does_not(self):
        self.assertFalse(decide(FakeGh(), files={"checks.yml": CHECKS.replace("ruff check .", "ruff check app")})[1])
        self.assertTrue(decide(FakeGh(), files={"checks.yml": CHECKS.replace("# a comment", "# another")})[1])
        other_job = CHECKS.replace("      - run: pytest", "      - run: pytest -x")
        self.assertTrue(decide(FakeGh(), files={"checks.yml": other_job})[1], "another job is not in the hash")

    def test_head_behind_dev(self):
        for compare in ("behind", "diverged"):
            code, trusted, line = decide(FakeGh(compare=compare))
            self.assertEqual((code, trusted), (0, False), compare)
            self.assertIn("does not contain the latest dev", line)

    def test_no_status(self):
        for rows in ([], [status(context="ci / ready")]):
            code, trusted, line = decide(FakeGh(rows))
            self.assertEqual((code, trusted), (0, False))
            self.assertIn("no vanguard/local-check status", line)

    def test_two_statuses_newest_wins(self):
        old_green = status(created="2026-12-15T09:00:00Z", sid=1)
        new_red = status(state="failure", created="2026-12-15T10:00:00Z", sid=2)
        self.assertFalse(decide(FakeGh([new_red, old_green]))[1])
        old_red = status(state="failure", created="2026-12-15T09:00:00Z", sid=1)
        new_green = status(created="2026-12-15T10:00:00Z", sid=2)
        self.assertTrue(decide(FakeGh([old_red, new_green]))[1])
        same_time = [status(state="error", sid=7), status(sid=8)]
        self.assertTrue(decide(FakeGh(same_time))[1], "same created_at: the higher id is newer")

    def test_red_or_pending_status(self):
        for state in ("failure", "error", "pending"):
            code, trusted, line = decide(FakeGh([status(state=state)]))
            self.assertEqual((code, trusted), (0, False), state)
            self.assertIn(f"is {state}", line)

    def test_malformed_description(self):
        for d in ("", f"tree={TREE} gates={VANGUARD_HASH} v2", f"tree={TREE} gates={VANGUARD_HASH[:63]} v1",
                  f"tree={TREE.upper()} gates={VANGUARD_HASH} v1", f" tree={TREE} gates={VANGUARD_HASH} v1"):
            self.assertFalse(decide(FakeGh([status(description=d)]))[1], d)

    def test_job_in_no_or_two_pull_request_workflows(self):
        self.assertFalse(decide(FakeGh(), files={"checks.yml": CHECKS.replace("  local:", "  lint:")})[1])
        code, trusted, line = decide(FakeGh(), files={"checks.yml": CHECKS, "more.yml": CHECKS})
        self.assertFalse(trusted)
        self.assertIn("2 pull-request workflows", line)
        push_only = CHECKS.replace("  pull_request:", "  push:")
        self.assertTrue(decide(FakeGh(), files={"checks.yml": CHECKS, "push.yml": push_only})[1],
                        "a workflow without a pull_request trigger does not count (Vanguard's rule)")
        self.assertTrue(decide(FakeGh(), files={"checks.yml": CHECKS, "other.yaml": CHECKS})[1],
                        ".yaml files are not read (Vanguard globs *.yml)")

    def test_string_trigger_counts(self):
        one = CHECKS.replace("on:\n  pull_request:\n    branches: [dev]\n", "on: pull_request\n")
        self.assertTrue(decide(FakeGh(), files={"checks.yml": one})[1])

    def test_not_a_pull_request(self):
        fake = FakeGh()
        code, trusted, line = decide(fake, HEAD_SHA="")
        self.assertEqual((code, trusted), (0, False))
        self.assertIn("not a pull request", line)
        self.assertEqual(fake.calls, [])

    def test_a_failed_read_is_not_trusted_and_does_not_fail_the_step(self):
        for part in ("statuses", "compare"):
            code, trusted, line = decide(FakeGh(fail=part))
            self.assertEqual((code, trusted), (0, False), part)
            self.assertIn("a read failed", line)


class Hash(unittest.TestCase):
    def test_hash_equals_vanguards(self):
        with Checkout() as ws:
            self.assertEqual(lp.gates_hash(ws, "local"), (VANGUARD_HASH, ""))

    def test_serialisation(self):
        self.assertEqual(lp.job_hash({"b": 1, "a": "é"}),
                         __import__("hashlib").sha256('{"a":"é","b":1}'.encode("utf-8")).hexdigest())


class Inputs(unittest.TestCase):
    def test_bad_inputs_fail_the_step(self):
        for key, value in (("REPO", "../x"), ("LOGIN", ""), ("LOGIN", "a b"), ("JOB", "x;y"), ("BASE", "a..b"),
                           ("HEAD_SHA", "abc")):
            code, trusted, line = decide(FakeGh(), **{key: value})
            self.assertEqual((code, trusted), (1, False), key)
            self.assertIn("bad input", line)

    def test_defaults(self):
        inp = lp.parse_inputs({"REPO": REPO, "LOGIN": LOGIN, "HEAD_SHA": HEAD})
        self.assertEqual((inp["job"], inp["base"], inp["workspace"]), ("local", "dev", "."))

    def test_main_writes_the_output_and_one_summary_line(self):
        with Checkout() as ws, tempfile.TemporaryDirectory() as d:
            out, summary = pathlib.Path(d, "out"), pathlib.Path(d, "sum")
            with mock.patch.dict(os.environ, {**env(ws), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}), \
                    mock.patch.object(lp, "gh", FakeGh()), mock.patch.object(lp, "git_tree", lambda _: TREE), \
                    mock.patch("builtins.print"):
                self.assertEqual(lp.main(), 0)
            self.assertEqual(out.read_text(), "trusted=true\n")
            self.assertEqual(len(summary.read_text().splitlines()), 1)

    def test_git_tree_reads_the_checkout(self):
        self.assertRegex(lp.git_tree(str(ROOT)), r"^[0-9a-f]{40}$")


class Action(unittest.TestCase):
    def test_inputs_and_outputs(self):
        self.assertEqual(sorted(ACTION["inputs"]), ["base", "job", "login", "path", "token"])
        self.assertEqual(ACTION["inputs"]["job"]["default"], "local")
        self.assertTrue(ACTION["inputs"]["login"]["required"])
        self.assertEqual(ACTION["outputs"]["trusted"]["value"], "${{ steps.proof.outputs.trusted || 'false' }}")

    def test_values_come_in_through_env_and_the_script_runs_from_the_action(self):
        step = next(s for s in ACTION["runs"]["steps"] if s.get("id") == "proof")
        self.assertNotIn("${{", step["run"])
        self.assertIn("scripts/local_proof.py", step["run"])
        self.assertEqual(step["env"]["HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertIn("pyyaml==6.0.3", step["run"])


if __name__ == "__main__":
    unittest.main()
