#!/usr/bin/env python3
"""The `ready` summary of a CI workflow (PIPE-SIMPLE v2 D6, charter principle 4: one required summary check per repo).

ready.yml runs this as the caller's last job, `ci / ready`, the one row the merge tool reads. It passes when every job
the caller's workflow holds passed, and fails otherwise, with a table: job | result | how to reproduce locally.

    NEEDS='<toJSON(needs)>' WORKFLOW_REF=<github.workflow_ref> SKIPPABLE='<job ids>' REPRODUCE='<job: command lines>' \
        python3 ready.py

Rules (fail closed: anything not known good is a failure):
1. NEEDS is the caller's `needs` context as JSON: a non-empty object of job id -> {"result": ...}. Unparsable, empty or
   another shape fails.
2. The caller's workflow file (WORKFLOW_REF, `<owner>/<repo>/.github/workflows/<file>@<ref>`, read from the checkout of
   the caller at the run's commit in the working directory) has exactly one job that calls ready.yml; that job's `if:`
   is exactly `always()` (with or without `${{ }}`; anything more, such as `always() && ...`, could skip the summary,
   and a skipped row is not a failure to the merge tool) and its `needs:` names every other job of the file, and NEEDS holds
   exactly those jobs. A job the summary does not wait on would be missing from the one row the merge tool reads.
3. Each needed job's result: `success` passes. `skipped` passes only for a job listed in SKIPPABLE (a job its own `if:`
   skips, such as a path filter); a job skipped because a job it needs failed or was cancelled fails anyway, since that
   job is needed here too (rule 2). `failure`, `cancelled`, a missing or any other result fails. A SKIPPABLE name that is
   not a needed job fails (a typo would otherwise excuse nothing and hide the mistake).
4. SKIP_DRAFT `true` (ready.yml's skip_draft input, DEV-SPEED-1, founder 2026-11-23: draft pull requests run no CI):
   ready.yml skips this job on a draft, so the row reads skipped there (the merge tool holds a draft and reads a skipped
   summary as red, vanguard F421). A job skipped on a draft must run once the pull request leaves draft, so every
   workflow file of the caller that reads `github.event.pull_request.draft`, and the caller's own workflow, must
   trigger on pull_request with `types` naming ready_for_review, opened, reopened and synchronize. A file it cannot
   read or parse fails. Without it a path that skipped on the draft would stay skipped, and a skipped row the merge tool
   lets pass (a when_run check) would merge with no CI run on the head.
5. WARN (founder decisions 747/748, T170: only build/boot, security, sign-in/access, money and data block): job ids whose
   result is shown but never fails the summary (layout, timing, workflow-shape, docs and Dependabot-only jobs). A
   warned job that did not pass reads `<result> (warning, does not block)` and prints a ::warning::. A WARN name that is
   not a needed job fails (rule 3's typo guard), and so does a name in both WARN and SKIPPABLE.
6. FLAKY (T195): a needed job may set the output `flaky` (the caller's test runner retries a failed test once;
   the names of tests that failed and then passed on that retry, space- or comma-separated). A job that passed with a
   non-empty `flaky` reads `success (flaky: <names>; open a fix task)` and prints a ::warning::. It never blocks and
   never excuses a job that did not pass.
7. DEPENDABOT (T195): when PR_AUTHOR (who opened the pull request) and ACTOR (who triggered this run: a person's push
   onto a Dependabot branch is that person's) are both `dependabot[bot]` and ALWAYS_BLOCK is not empty, every needed
   job warns (rule 5) except those listed in
   ALWAYS_BLOCK (build/boot, secret scan, sign-in and data tests) and those listed SKIPPABLE. An ALWAYS_BLOCK name that
   is not a needed job, or one also listed WARN, fails (rule 3's typo guard). Any other author: ALWAYS_BLOCK changes
   nothing, and an empty ALWAYS_BLOCK changes nothing for Dependabot either (fail closed: a caller that names no
   blocking job keeps every job blocking).
REPRODUCE lines `<job>: <command>` fill the third column; a job without one reads DEFAULT_REPRODUCE.
Needs PyYAML (the workflow installs pyyaml==6.0.3 in a venv, as actions/pins does).
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys

import yaml

RESULTS = ("success", "failure", "cancelled", "skipped")
JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,99}", re.ASCII)
WORKFLOW_REF = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/(\.github/workflows/[A-Za-z0-9._-]+\.ya?ml)@[^\s]+", re.ASCII)
READY_USES = re.compile(r"(?:^\./|^onepeek/\.github/)\.github/workflows/ready\.yml(?:@|$)", re.I)
ALWAYS = re.compile(r"\s*(?:always\(\)|\$\{\{\s*always\(\)\s*\}\})\s*")
DEFAULT_REPRODUCE = "vanguard local-ci <worktree> --jobs <job>"
DRAFT_READ = re.compile(r"github\.event\.pull_request\.draft\b")
DRAFT_TYPES = ("opened", "reopened", "synchronize", "ready_for_review")  # rule 4
DEPENDABOT = "dependabot[bot]"  # rule 7
TEST_NAME = re.compile(r"[^\s,]{1,200}")


class NotReady(Exception):
    """A rule the summary cannot check, or a broken one: the summary fails with this message."""


def parse_needs(text: str) -> dict[str, str]:
    """job id -> result from the `needs` context JSON (rule 1)."""
    try:
        data = json.loads(text or "")
    except ValueError as e:
        raise NotReady(f"the needs context is not JSON ({e}); pass needs: ${{{{ toJSON(needs) }}}}") from None
    if not isinstance(data, dict) or not data:
        raise NotReady("the needs context is empty or not an object: the ready job must need every other job")
    out = {}
    for job, value in data.items():
        if not JOB_ID.fullmatch(str(job)):
            raise NotReady(f"the needs context names {str(job)[:60]!r}, which is not a job id")
        out[job] = str(value.get("result", "")) if isinstance(value, dict) else ""
    return out


def parse_flaky(text: str) -> dict[str, list[str]]:
    """job id -> names of tests that passed only on their retry, from each job's `flaky` output (rule 6)."""
    data = json.loads(text)  # parse_needs has already accepted the same text
    out = {}
    for job, value in data.items():
        outputs = value.get("outputs") if isinstance(value, dict) else None
        raw = outputs.get("flaky") if isinstance(outputs, dict) else None
        if isinstance(raw, str) and raw.strip():
            out[str(job)] = TEST_NAME.findall(raw)[:20]
    return out


def needs_list(job: dict) -> list[str]:
    raw = job.get("needs", [])
    raw = [raw] if isinstance(raw, str) else raw
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
        raise NotReady("the ready job's needs: is not a job id or a list of them")
    return raw


def check_workflow(ref: str, root: pathlib.Path, needed: set[str]) -> None:
    """Rule 2: the caller's ready job runs always and waits on every other job of its workflow."""
    m = WORKFLOW_REF.fullmatch(ref or "")
    if not m:
        raise NotReady(f"cannot tell the calling workflow from github.workflow_ref {str(ref)[:120]!r}")
    path = root / m.group(1)
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise NotReady(f"cannot read the calling workflow {m.group(1)}: {type(e).__name__}") from None
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict) or not all(isinstance(j, dict) for j in jobs.values()):
        raise NotReady(f"{m.group(1)} has no jobs: mapping of jobs")
    ready = [k for k, j in jobs.items() if READY_USES.search(str(j.get("uses", "")).strip())]
    if len(ready) != 1:
        raise NotReady(f"{m.group(1)} must call ready.yml from exactly one job; found {len(ready)}")
    job = jobs[ready[0]]
    if ALWAYS.fullmatch(str(job.get("if", ""))) is None:
        raise NotReady(f"{m.group(1)} job {ready[0]} needs `if: ${{{{ always() }}}}`: without it a failure skips the summary")
    others = set(jobs) - {ready[0]}
    declared = set(needs_list(job))
    if declared != others:
        missing, extra = sorted(others - declared), sorted(declared - others)
        raise NotReady(f"{m.group(1)} job {ready[0]} must need every other job: missing {missing or 'none'}, "
                       f"not a job {extra or 'none'}")
    if needed != others:
        raise NotReady(f"the needs context ({sorted(needed)}) is not the jobs of {m.group(1)} ({sorted(others)}): "
                       "pass needs: ${{ toJSON(needs) }}")


def pr_types(doc) -> list[str] | None:
    """The pull_request trigger's types of a parsed workflow (PyYAML reads `on:` as True), GitHub's default
    (opened, reopened, synchronize) when it lists none, or None when the workflow has no pull_request trigger."""
    on = doc.get("on", doc.get(True)) if isinstance(doc, dict) else None
    default = ["opened", "reopened", "synchronize"]
    if on == "pull_request" or (isinstance(on, list) and "pull_request" in on):
        return default
    if not isinstance(on, dict) or "pull_request" not in on:
        return None
    pr = on["pull_request"]
    if not isinstance(pr, dict) or pr.get("types") is None:
        return default
    types = pr["types"]
    types = [types] if isinstance(types, str) else types
    return [str(t) for t in types] if isinstance(types, list) else []


def check_draft_triggers(ref: str, root: pathlib.Path) -> None:
    """Rule 4: every workflow that skips work on a draft runs again when the pull request leaves draft."""
    m = WORKFLOW_REF.fullmatch(ref or "")
    own = m.group(1) if m else ""
    folder = root / ".github/workflows"
    files = sorted(p for p in folder.glob("*.y*ml") if p.suffix in (".yml", ".yaml")) if folder.is_dir() else []
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise NotReady(f"skip_draft: cannot read {rel}: {type(e).__name__}") from None
        if rel != own and not DRAFT_READ.search(text):
            continue
        try:
            types = pr_types(yaml.safe_load(text))
        except yaml.YAMLError as e:
            raise NotReady(f"skip_draft: cannot parse {rel}: {type(e).__name__}") from None
        if types is None and rel != own:
            continue  # reads the draft flag but never runs on a pull request: nothing skipped there to re-run
        missing = [t for t in DRAFT_TYPES if t not in (types or [])]
        if missing:
            raise NotReady(f"skip_draft: {rel} skips work on a draft but its pull_request types lack {missing}: "
                           "a job skipped on the draft would never run once it is ready")


def reproduce_map(text: str) -> dict[str, str]:
    out = {}
    for line in (text or "").splitlines():
        job, sep, cmd = line.partition(":")
        if sep and JOB_ID.fullmatch(job.strip()) and cmd.strip():
            out[job.strip()] = cmd.strip()
    return out


def cell(text: str) -> str:
    """Text safe inside one markdown table cell."""
    return re.sub(r"[\r\n|`]", " ", text)[:200]


def verdict(needs: dict[str, str], skippable: set[str], warn: frozenset[str] = frozenset(),
            flaky: dict[str, list[str]] | None = None) -> list[tuple[str, str, bool]]:
    """(job, shown result, ok) per needed job, rules 3, 5 and 6."""
    flaky = flaky or {}
    unknown = sorted(skippable - set(needs))
    if unknown:
        raise NotReady(f"skippable names {unknown}, which the ready job does not need")
    unknown = sorted(warn - set(needs))
    if unknown:
        raise NotReady(f"warn names {unknown}, which the ready job does not need")
    both = sorted(warn & skippable)
    if both:
        raise NotReady(f"{both} listed in both warn and skippable: list a job in one of them")
    rows = []
    for job in sorted(needs):
        result = needs[job]
        if job in warn and result != "success":
            shown = result if result in RESULTS else f"unknown result {cell(result)!r}"
            rows.append((job, f"{shown} (warning, does not block)", True))
        elif result == "success" and flaky.get(job):
            rows.append((job, f"success (flaky: {cell(' '.join(flaky[job]))}; open a fix task)", True))
        elif result == "success":
            rows.append((job, "success", True))
        elif result == "skipped" and job in skippable:
            rows.append((job, "skipped by its own if (listed skippable)", True))
        elif result == "skipped":
            rows.append((job, "skipped, and not listed skippable", False))
        elif result in RESULTS:
            rows.append((job, result, False))
        else:
            rows.append((job, f"unknown result {cell(result)!r}", False))
    return rows


def dependabot_warn(env: dict, needed: set[str], skippable: set[str], warn: frozenset[str]) -> frozenset[str]:
    """Rule 7: on a Dependabot pull request every needed job warns but the ALWAYS_BLOCK ones (and SKIPPABLE ones)."""
    block = frozenset(env.get("ALWAYS_BLOCK", "").split())
    bad = [b for b in block if not JOB_ID.fullmatch(b)]
    if bad:
        raise NotReady(f"always_block holds {cell(bad[0])!r}, which is not a job id")
    unknown = sorted(block - needed)
    if unknown:
        raise NotReady(f"always_block names {unknown}, which the ready job does not need")
    both = sorted(block & warn)
    if both:
        raise NotReady(f"{both} listed in both warn and always_block: list a job in one of them")
    if not block or env.get("PR_AUTHOR", "").strip() != DEPENDABOT or env.get("ACTOR", "").strip() != DEPENDABOT:
        return warn
    return frozenset(needed - block - skippable) | warn


def run(env: dict, root: pathlib.Path) -> tuple[int, str]:
    """(exit code, table text)."""
    try:
        needs = parse_needs(env.get("NEEDS", ""))
        check_workflow(env.get("WORKFLOW_REF", ""), root, set(needs))
        flag = env.get("SKIP_DRAFT", "").strip().lower()
        if flag not in ("", "true", "false"):
            raise NotReady(f"SKIP_DRAFT is {cell(flag)!r}, not true or false")
        if flag == "true":
            check_draft_triggers(env.get("WORKFLOW_REF", ""), root)
        skippable = set(env.get("SKIPPABLE", "").split())
        bad = [s for s in skippable if not JOB_ID.fullmatch(s)]
        if bad:
            raise NotReady(f"skippable holds {cell(bad[0])!r}, which is not a job id")
        warn = frozenset(env.get("WARN", "").split())
        bad = [w for w in warn if not JOB_ID.fullmatch(w)]
        if bad:
            raise NotReady(f"warn holds {cell(bad[0])!r}, which is not a job id")
        warn = dependabot_warn(env, set(needs), skippable, warn)
        rows = verdict(needs, skippable, warn, parse_flaky(env.get("NEEDS", "")))
    except NotReady as e:
        table = "| job | result | how to reproduce locally |\n|---|---|---|\n" \
                f"| (ready) | failed: {cell(str(e))} | read the caller's workflow and ready.yml's header |"
        return 1, table + f"\n::error::{e}"
    how = reproduce_map(env.get("REPRODUCE", ""))
    lines = ["| job | result | how to reproduce locally |", "|---|---|---|"]
    for job, shown, ok in rows:
        cmd = "" if ok else cell(how.get(job, DEFAULT_REPRODUCE.replace("<job>", job)))
        lines.append(f"| {job} | {shown} | {'`' + cmd + '`' if cmd else ''} |")
    failed = [job for job, _, ok in rows if not ok]
    warned = [job for job, shown, _ in rows if shown.endswith("(warning, does not block)")]
    flaky = [job for job, shown, _ in rows if shown.startswith("success (flaky:")]
    text = "\n".join(lines)
    if flaky:
        text += f"\n::warning::{', '.join(flaky)} passed only after retrying a test (flaky); open a fix task."
    if warned:
        text += f"\n::warning::{', '.join(warned)} did not pass (warning only, does not block); see the table above."
    if failed:
        text += f"\n::error::not ready: {', '.join(failed)} did not pass; see the table above."
    return (1 if failed else 0), text


def main() -> int:
    code, text = run(dict(os.environ), pathlib.Path.cwd())
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("### ready\n\n" + "\n".join(ln for ln in text.splitlines() if not ln.startswith("::")) + "\n")
        except OSError:
            print("::warning::Could not write the job summary; the table above and the exit status decide.")
    return code


if __name__ == "__main__":
    sys.exit(main())
