#!/usr/bin/env python3
"""Trust a laptop's `local` job result for this pull request head (T356 Contract 2; T348 posts it).

actions/local-proof runs this as the first step of a repo's `local` job in PR CI. It answers `trusted=true` only when
the laptop already ran that very job on this very tree, so the job's other steps may be skipped:

    REPO=<owner/name> HEAD_SHA=<github.event.pull_request.head.sha> LOGIN=<status creator login> JOB=local \
        BASE=dev WORKSPACE=<checkout> python3 local_proof.py

Rules (fail closed: anything not proven gives trusted=false and the job runs its steps):
1. The newest commit status (created_at, then id) with context `vanguard/local-check` on HEAD_SHA exists, has state
   `success` and a description `tree=<40 hex> gates=<64 hex> v1`. A newer red or pending one wins over an older green.
2. Its creator's login equals LOGIN (Vanguard posts it as the Pusher App; nobody else's status is believed).
3. Its tree equals `git rev-parse HEAD^{tree}` of the checkout (the files CI has are the files the laptop checked).
4. Its gate hash equals the hash of job JOB in the checkout: the one pull-request workflow (`.github/workflows/*.yml`
   with a `pull_request` trigger) that has a job with that id; none or more than one: no proof. The hash is sha256 of
   the job mapping from yaml.safe_load, written as json.dumps(sort_keys=True, separators=(",", ":"),
   ensure_ascii=False, default=str), UTF-8: byte for byte the one Vanguard computes (vanguard/ci/local_ci.py
   gates_hash), so comments and layout do not change it and any change to the job does.
5. HEAD_SHA contains the current tip of BASE (`compare/<BASE>...<HEAD_SHA>` is `ahead` or `identical`, the API form of
   `git merge-base --is-ancestor origin/<BASE> HEAD` that needs no deep fetch), so the merge ref adds no code the
   laptop did not see.
No pull request (HEAD_SHA empty) or a failed read gives false with the reason. Bad inputs (the caller's mistake) fail the
step (exit 1). It writes output `trusted` (`true`/`false`) and one summary line either way. The `gh` CLI does the API
calls (GH_TOKEN: statuses: read, contents: read); PyYAML parses the workflows.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import yaml

CONTEXT = "vanguard/local-check"
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPO = re.compile(r"(?!\.+/)[A-Za-z0-9._-]+/(?!\.+$)[A-Za-z0-9._-]+", re.ASCII)
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?", re.ASCII)
JOB = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,99}", re.ASCII)
BRANCH = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", re.ASCII)
DESCRIPTION = re.compile(r"tree=([0-9a-f]{40}) gates=([0-9a-f]{64}) v1", re.ASCII)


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


def git_tree(workspace: str) -> str:
    """The checkout's HEAD tree; tests replace this."""
    done = subprocess.run(["git", "-C", workspace, "rev-parse", "HEAD^{tree}"], capture_output=True, text=True,
                          check=False)
    if done.returncode != 0:
        raise GhError(f"git rev-parse HEAD^{{tree}} failed: {done.stderr.strip()[:200]}")
    return done.stdout.strip()


def api_json(path: str):
    try:
        return json.loads(gh("api", path) or "null")
    except ValueError as e:
        raise GhError(f"gh api {path.split('?')[0]}: not JSON ({e})") from None


def parse_inputs(env: dict) -> dict:
    repo = env.get("REPO", "").strip()
    if not REPO.fullmatch(repo):
        raise BadInput(f"REPO must be <owner>/<name>, got {repo[:60]!r}")
    login = env.get("LOGIN", "").strip()
    if not LOGIN.fullmatch(login):
        raise BadInput(f"login must be a GitHub login (an App's ends in [bot]), got {login[:60]!r}")
    job = env.get("JOB", "").strip() or "local"
    if not JOB.fullmatch(job):
        raise BadInput(f"job {job[:60]!r} is not a job id")
    base = env.get("BASE", "").strip() or "dev"
    if not BRANCH.fullmatch(base):
        raise BadInput(f"base {base[:60]!r} is not a branch name")
    head = env.get("HEAD_SHA", "").strip()
    if head and not SHA.fullmatch(head):
        raise BadInput(f"HEAD_SHA must be a 40-character commit sha, got {head[:60]!r}")
    return {"repo": repo, "login": login, "job": job, "base": base, "head": head,
            "workspace": env.get("WORKSPACE", "").strip() or "."}


def job_hash(job: object) -> str:
    """Contract 2: byte for byte Vanguard's gates_hash of a job mapping."""
    text = json.dumps(job, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def gates_hash(workspace: str, job: str) -> tuple[str, str]:
    """(hash, '') of job `job` in the one pull-request workflow that has it, or ('', reason)."""
    found = []
    for path in sorted(pathlib.Path(workspace, ".github/workflows").glob("*.yml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return "", f"{path.name} cannot be read as YAML"
        if not isinstance(doc, dict):
            continue
        on = doc.get("on", doc.get(True)) or {}
        triggers = [on] if isinstance(on, str) else list(on) if isinstance(on, (dict, list)) else []
        jobs = doc.get("jobs")
        if "pull_request" in triggers and isinstance(jobs, dict) and job in jobs:
            found.append((path.name, jobs[job]))
    if len(found) != 1:
        names = ", ".join(n for n, _ in found) or "none"
        return "", f"{len(found)} pull-request workflows have a `{job}` job ({names}); exactly one is needed"
    name, mapping = found[0]
    if not isinstance(mapping, dict):
        return "", f"the `{job}` job of {name} is not a mapping"
    return job_hash(mapping), ""


def newest_status(inp: dict) -> dict | None:
    """Rule 1: the newest status of context CONTEXT on the head (the list API returns every status, newest first)."""
    data = api_json(f"repos/{inp['repo']}/commits/{inp['head']}/statuses?per_page=100")
    rows = [s for s in data if isinstance(s, dict) and s.get("context") == CONTEXT] if isinstance(data, list) else []
    if not rows:
        return None
    return max(rows, key=lambda s: (str(s.get("created_at", "")), s.get("id") if isinstance(s.get("id"), int) else 0))


def contains_base(inp: dict) -> tuple[bool, str]:
    """Rule 5: (True, '') when the head contains the base branch's tip, else (False, reason)."""
    data = api_json(f"repos/{inp['repo']}/compare/{inp['base']}...{inp['head']}")
    status = data.get("status") if isinstance(data, dict) else None
    if status in ("ahead", "identical"):
        return True, ""
    behind = data.get("behind_by") if isinstance(data, dict) else None
    return False, f"the head does not contain the latest {inp['base']} ({str(status)[:20]}, {behind} behind)"


def decide(inp: dict) -> tuple[bool, str]:
    """(trusted, reason)."""
    if not inp["head"]:
        return False, "not a pull request (no head commit)"
    status = newest_status(inp)
    if status is None:
        return False, f"no {CONTEXT} status on {inp['head'][:12]}"
    if status.get("state") != "success":
        return False, f"the newest {CONTEXT} status is {str(status.get('state'))[:20]}"
    creator = str((status.get("creator") or {}).get("login", "")) if isinstance(status.get("creator"), dict) else ""
    if creator != inp["login"]:
        return False, f"the status was posted by {creator[:60] or 'nobody'}, not {inp['login']}"
    m = DESCRIPTION.fullmatch(str(status.get("description", "")))
    if not m:
        return False, "the status description is not `tree=<sha> gates=<sha256> v1`"
    tree, gates = m.group(1), m.group(2)
    here = git_tree(inp["workspace"])
    if tree != here:
        return False, f"the laptop checked tree {tree[:12]}, this checkout is {here[:12]}"
    want, why = gates_hash(inp["workspace"], inp["job"])
    if not want:
        return False, why
    if gates != want:
        return False, f"the `{inp['job']}` job changed since the laptop ran it (gates {gates[:12]}, now {want[:12]})"
    ok, why = contains_base(inp)
    if not ok:
        return False, why
    return True, f"{inp['login']} ran `{inp['job']}` green at tree {tree[:12]} (gates {gates[:12]}), head contains {inp['base']}"


def run(env: dict) -> tuple[int, bool, str]:
    """(exit code, trusted, summary line)."""
    try:
        inp = parse_inputs(env)
    except BadInput as e:
        return 1, False, f"local-proof: bad input: {e}"
    try:
        trusted, why = decide(inp)
    except GhError as e:
        trusted, why = False, f"a read failed ({e})"
    if trusted:
        return 0, True, f"local-proof: trusted, skipping the job's steps: {why}."
    return 0, False, f"local-proof: not trusted, running the job's steps: {why}."


def main() -> int:
    code, trusted, line = run(dict(os.environ))
    print(line if code == 0 else f"::error::{line}")
    for name, text in (("GITHUB_OUTPUT", f"trusted={'true' if trusted else 'false'}\n"),
                       ("GITHUB_STEP_SUMMARY", line + "\n")):
        target = os.environ.get(name, "")
        if target:
            with open(target, "a", encoding="utf-8") as f:
                f.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
