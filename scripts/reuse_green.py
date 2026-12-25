#!/usr/bin/env python3
"""Reuse a green result for the same tree (T356, CI/CD under 10 min: each gate runs once per tree).

reuse-green.yml runs this in a caller's workflow before its gate jobs. It finds the newest completed run of the SAME
workflow file that already ran the gates on the same tree, and answers `reused=true` only when that is proven:

    TREE=<tree sha of this checkout> REPO=<owner/name> WORKFLOW_REF=<github.workflow_ref> GATES='tests,coverage' \
        SOURCE_EVENT=push SOURCE_BRANCH=dev EVENT_NAME=<github.event_name> SHA=<github.sha> \
        PR_HEAD_SHA=<github.event.pull_request.head.sha> RUN_ID=<github.run_id> ARTIFACTS='' SOURCE_WORKFLOW='' \
        python3 reuse_green.py

SOURCE_WORKFLOW (optional, T356 decision 1496): a plain workflow file name of the same repository (`checks.yml`: no
path, no other repository, [A-Za-z0-9._-] ending .yml or .yaml) whose runs are the source instead of this workflow's own
(a design-system prerelease on push to dev reusing checks.yml's green pull request run). Empty: this workflow's file,
read from WORKFLOW_REF. Every rule below reads "this workflow file" as the source file, the tested-tree record included.

The source commit (whose run is reused):
- SOURCE_EVENT `push` (a release pull request reusing the dev push run): PR_HEAD_SHA (the pull request's head, the dev
  commit), or SHA when there is no pull request (a workflow_dispatch on that commit). The source run's tree is that
  commit's tree (`git/commits/{sha}`). Only runs on branch SOURCE_BRANCH count.
- SOURCE_EVENT `pull_request` (a dev push reusing the merged pull request's run): the head of the pull request merged
  into SOURCE_BRANCH as commit SHA (`commits/{SHA}/pulls`: merged, base SOURCE_BRANCH, merge_commit_sha SHA). The
  source run's tree is the one its `ready` job recorded in artifact `tested-tree` (ready.yml `tested_tree` input): one
  line `<tree sha> <workflow file> <gate set version>`, for the merge ref the run tested. The workflow file must be
  this workflow's; GATE_VERSION, when set, must equal the recorded version.

Rules (fail closed: anything not proven gives reused=false, and the caller runs its full gates):
1. The source run is the newest completed run (created_at, then id) of this workflow file with head_sha = the source
   commit and event = SOURCE_EVENT, other than this run. None: false.
2. Its conclusion is `success` (a failed, cancelled, timed-out or skipped source never passes).
3. Every name in GATES matches at least one job of its latest attempt, and every matching job concluded `success` (a
   skipped gate job is not a pass). A job matches gate `g` when its name is `g`, starts with `g / ` (a job that calls a
   reusable workflow) or starts with `g (` (a matrix leg).
4. The source tree (rule above) equals TREE.
5. ARTIFACTS (optional, comma-separated artifact names, S11): each one is a live (not expired) artifact of the source
   run, so the caller can join it instead of re-running what made it (backend unit coverage data at the merge to dev).
   One missing or expired: false (the caller re-runs that tier). The caller downloads them with
   actions/download-artifact `run-id: <output source_run_id>` and `github-token` (actions: read).
SOURCE_GREEN (T411): `source_green=true` only when rules 1, 2, 3 and 5 pass and rule 4 fails with a tree that was read:
the source commit was green, but on another tree (dev moved under the pull request), so the caller may run a short check
of the merged tree instead of its full gates. A tree that cannot be read (no record, another gate set version) is not
another tree: false. Never true together with `reused`.
A read that fails (gh error, missing or expired artifact, a malformed record) gives false for both with the reason. Bad inputs
(the caller's mistake) fail the job (exit 1). It writes outputs `reused`, `source_green`, `source_run` (the run's URL, or empty) and
`source_run_id` (its id when reused, else empty) and one summary line either way. Standard library only; the `gh` CLI does the API calls (GH_TOKEN: actions: read,
contents: read, pull-requests: read).
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPO = re.compile(r"(?!\.+/)[A-Za-z0-9._-]+/(?!\.+$)[A-Za-z0-9._-]+", re.ASCII)
BRANCH = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", re.ASCII)
GATE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9 _./()-]{0,99}", re.ASCII)
VERSION = re.compile(r"[A-Za-z0-9._-]{1,40}", re.ASCII)
ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
RUN_ID = re.compile(r"[0-9]{1,20}", re.ASCII)
WORKFLOW_FILE = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.ya?ml", re.ASCII)  # a plain name, no path
WORKFLOW_REF = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/(\.github/workflows/[A-Za-z0-9._-]+\.ya?ml)@\S+", re.ASCII)
EVENTS = ("pull_request", "push")
ARTIFACT = "tested-tree"
RECORD_FILE = "tested-tree.txt"


class GhError(Exception):
    """A gh call failed."""


class BadInput(Exception):
    """The caller passed an input this script refuses."""


def gh(*args: str) -> str:
    """Run the gh CLI and return stdout; tests replace this."""
    done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise GhError(f"gh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def download(repo: str, run_id: int, dest: str) -> None:
    """Download the run's tested-tree artifact into dest; tests replace this."""
    gh("run", "download", str(run_id), "-R", repo, "-n", ARTIFACT, "-D", dest)


def api_json(path: str):
    try:
        return json.loads(gh("api", path) or "null")
    except ValueError as e:
        raise GhError(f"gh api {path.split('?')[0]}: not JSON ({e})") from None


def parse_inputs(env: dict) -> dict:
    tree = env.get("TREE", "").strip()
    if not SHA.fullmatch(tree):
        raise BadInput(f"TREE must be a 40-character tree sha, got {tree[:60]!r}")
    repo = env.get("REPO", "").strip()
    if not REPO.fullmatch(repo):
        raise BadInput(f"REPO must be <owner>/<name>, got {repo[:60]!r}")
    m = WORKFLOW_REF.fullmatch(env.get("WORKFLOW_REF", "").strip())
    if not m:
        raise BadInput(f"cannot tell the workflow file from WORKFLOW_REF {env.get('WORKFLOW_REF', '')[:120]!r}")
    workflow = m.group(1)
    source_workflow = env.get("SOURCE_WORKFLOW", "").strip()
    if source_workflow:
        if not WORKFLOW_FILE.fullmatch(source_workflow):
            raise BadInput(f"source_workflow must be a workflow file name of this repository, like checks.yml (no path), "
                           f"got {source_workflow[:60]!r}")
        workflow = f".github/workflows/{source_workflow}"
    gates = [g.strip() for g in env.get("GATES", "").split(",") if g.strip()]
    if not gates:
        raise BadInput("gates is empty: name the jobs that must have passed (comma-separated)")
    bad = [g for g in gates if not GATE.fullmatch(g)]
    if bad:
        raise BadInput(f"gates holds {bad[0][:60]!r}, which is not a job name")
    event = env.get("SOURCE_EVENT", "").strip()
    if event not in EVENTS:
        raise BadInput(f"source_event must be pull_request or push, got {event[:30]!r}")
    branch = env.get("SOURCE_BRANCH", "").strip()
    if not BRANCH.fullmatch(branch):
        raise BadInput(f"source_branch {branch[:60]!r} is not a branch name")
    version = env.get("GATE_VERSION", "").strip()
    if version and not VERSION.fullmatch(version):
        raise BadInput(f"gate_version {version[:60]!r} is not a version ([A-Za-z0-9._-], at most 40)")
    sha = env.get("SHA", "").strip()
    if not SHA.fullmatch(sha):
        raise BadInput(f"SHA must be a 40-character commit sha, got {sha[:60]!r}")
    pr_head = env.get("PR_HEAD_SHA", "").strip()
    if pr_head and not SHA.fullmatch(pr_head):
        raise BadInput(f"PR_HEAD_SHA must be a 40-character commit sha, got {pr_head[:60]!r}")
    run_id = env.get("RUN_ID", "").strip()
    if run_id and not RUN_ID.fullmatch(run_id):
        raise BadInput(f"RUN_ID must be digits, got {run_id[:30]!r}")
    artifacts = [a.strip() for a in env.get("ARTIFACTS", "").split(",") if a.strip()]
    bad = [a for a in artifacts if not ARTIFACT_NAME.fullmatch(a)]
    if bad:
        raise BadInput(f"artifacts holds {bad[0][:60]!r}, which is not an artifact name")
    return {"artifacts": artifacts, "tree": tree, "repo": repo, "workflow": workflow, "gates": gates, "event": event, "branch": branch,
            "version": version, "sha": sha, "pr_head": pr_head, "run_id": int(run_id) if run_id else 0}


def source_commit(inp: dict) -> tuple[str, str]:
    """(source commit sha, '') or ('', reason)."""
    if inp["event"] == "push":
        return inp["pr_head"] or inp["sha"], ""
    pulls = api_json(f"repos/{inp['repo']}/commits/{inp['sha']}/pulls?per_page=100")
    for pr in pulls if isinstance(pulls, list) else []:
        if not isinstance(pr, dict) or not pr.get("merged_at"):
            continue
        base = (pr.get("base") or {}).get("ref")
        head = (pr.get("head") or {}).get("sha", "")
        if base == inp["branch"] and pr.get("merge_commit_sha") == inp["sha"] and SHA.fullmatch(str(head)):
            return head, ""
    return "", f"no pull request merged into {inp['branch']} as {inp['sha'][:12]}"


def source_run(inp: dict, commit: str) -> dict | None:
    """Rule 1: the newest completed run of this workflow at commit with the source event."""
    name = inp["workflow"].rsplit("/", 1)[1]
    query = f"head_sha={commit}&event={inp['event']}&status=completed&per_page=100"
    if inp["event"] == "push":
        query += f"&branch={inp['branch']}"
    data = api_json(f"repos/{inp['repo']}/actions/workflows/{name}/runs?{query}")
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    runs = [r for r in runs or [] if isinstance(r, dict) and isinstance(r.get("id"), int)
            and r["id"] != inp["run_id"] and r.get("head_sha") == commit and r.get("event") == inp["event"]
            and r.get("status") == "completed" and r.get("path", inp["workflow"]) == inp["workflow"]]
    if not runs:
        return None
    return max(runs, key=lambda r: (str(r.get("created_at", "")), r["id"]))


def matches(name: str, gate: str) -> bool:
    return name == gate or name.startswith(gate + " / ") or name.startswith(gate + " (")


def gates_passed(inp: dict, run: dict) -> str:
    """Rule 3: '' when every gate passed, else the reason."""
    out = gh("api", "--paginate", f"repos/{inp['repo']}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100",
             "--jq", ".jobs[] | {name, conclusion}")
    try:
        jobs = [json.loads(line) for line in out.splitlines() if line.strip()]
    except ValueError as e:
        raise GhError(f"the run's jobs are not JSON ({e})") from None
    for gate in inp["gates"]:
        found = [j for j in jobs if isinstance(j, dict) and matches(str(j.get("name", "")), gate)]
        if not found:
            return f"gate {gate!r} has no job in the source run"
        bad = [j for j in found if j.get("conclusion") != "success"]
        if bad:
            return f"gate job {str(bad[0].get('name'))[:80]!r} concluded {str(bad[0].get('conclusion'))[:20]}"
    return ""


def recorded_tree(inp: dict, run: dict) -> tuple[str, str]:
    """(tree, '') from the run's tested-tree artifact, or ('', reason)."""
    data = api_json(f"repos/{inp['repo']}/actions/runs/{run['id']}/artifacts?name={ARTIFACT}&per_page=100")
    arts = data.get("artifacts") if isinstance(data, dict) else None
    live = [a for a in arts or [] if isinstance(a, dict) and a.get("name") == ARTIFACT and not a.get("expired")]
    if not live:
        return "", "the source run has no tested-tree record (missing or expired)"
    with tempfile.TemporaryDirectory() as d:
        download(inp["repo"], run["id"], d)
        path = pathlib.Path(d) / RECORD_FILE
        try:
            text = path.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError):
            return "", "the tested-tree record cannot be read"
    parts = text.strip().split()
    if len(parts) != 3 or not SHA.fullmatch(parts[0]):
        return "", "the tested-tree record is not `<tree> <workflow> <version>`"
    if parts[1] != inp["workflow"]:
        return "", f"the tested-tree record is for {parts[1][:80]}, not {inp['workflow']}"
    if inp["version"] and parts[2] != inp["version"]:
        return "", f"the gate set version changed ({parts[2][:40]} recorded, {inp['version']} now)"
    return parts[0], ""


def artifacts_live(inp: dict, run: dict) -> str:
    """Rule 5: '' when every named artifact is live in the source run, else the reason."""
    for name in inp["artifacts"]:
        data = api_json(f"repos/{inp['repo']}/actions/runs/{run['id']}/artifacts?name={name}&per_page=100")
        arts = data.get("artifacts") if isinstance(data, dict) else None
        if not [a for a in arts or [] if isinstance(a, dict) and a.get("name") == name and not a.get("expired")]:
            return f"the source run has no artifact {name} (missing or expired)"
    return ""


def commit_tree(inp: dict, commit: str) -> tuple[str, str]:
    data = api_json(f"repos/{inp['repo']}/git/commits/{commit}")
    tree = (data.get("tree") or {}).get("sha", "") if isinstance(data, dict) else ""
    return (tree, "") if SHA.fullmatch(str(tree)) else ("", "cannot read the source commit's tree")


def decide(inp: dict) -> tuple[bool, bool, str, str]:
    """(reused, source_green, source run URL, reason); never both true."""
    commit, why = source_commit(inp)
    if not commit:
        return False, False, "", why
    run = source_run(inp, commit)
    if run is None:
        return False, False, "", f"no completed {inp['event']} run of {inp['workflow']} at {commit[:12]}"
    url = str(run.get("html_url", ""))
    if run.get("conclusion") != "success":
        return False, False, url, f"the source run concluded {str(run.get('conclusion'))[:20]}"
    why = gates_passed(inp, run)
    if why:
        return False, False, url, why
    tree, why = recorded_tree(inp, run) if inp["event"] == "pull_request" else commit_tree(inp, commit)
    if not tree:
        return False, False, url, why
    missing = artifacts_live(inp, run)
    if tree != inp["tree"]:
        why = f"a different tree ({tree[:12]} tested, {inp['tree'][:12]} here)"
        return False, not missing, url, f"{why}; {missing or 'the source was green on its own tree'}"
    if missing:
        return False, False, url, missing
    if inp["artifacts"]:
        return True, False, url, f"same tree {tree[:12]}, gates {', '.join(inp['gates'])} green, artifacts {', '.join(inp['artifacts'])} passed on"
    return True, False, url, f"same tree {tree[:12]}, gates {', '.join(inp['gates'])} green"


def run(env: dict) -> tuple[int, bool, bool, str, str]:
    """(exit code, reused, source_green, source run URL, summary line)."""
    try:
        inp = parse_inputs(env)
    except BadInput as e:
        return 1, False, False, "", f"reuse-green: bad input: {e}"
    try:
        reused, green, url, why = decide(inp)
    except GhError as e:
        reused, green, url, why = False, False, "", f"a read failed ({e})"
    if reused:
        return 0, True, False, url, f"reuse-green: reused {url}: {why}."
    if green:
        return 0, False, True, url, f"reuse-green: not reused, but source_green ({url}): {why}."
    return 0, False, False, url, f"reuse-green: not reused, running the full gates: {why}{f' ({url})' if url else ''}."


def main() -> int:
    code, reused, green, url, line = run(dict(os.environ))
    print(line if code == 0 else f"::error::{line}")
    m = re.search(r"/actions/runs/([0-9]{1,20})$", url)
    run_id = m.group(1) if reused and m else ""
    outputs = f"reused={'true' if reused else 'false'}\nsource_green={'true' if green else 'false'}\nsource_run={url}\nsource_run_id={run_id}\n"
    for name, text in (("GITHUB_OUTPUT", outputs),
                       ("GITHUB_STEP_SUMMARY", line + "\n")):
        target = os.environ.get(name, "")
        if target:
            with open(target, "a", encoding="utf-8") as f:
                f.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
