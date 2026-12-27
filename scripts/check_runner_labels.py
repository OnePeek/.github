#!/usr/bin/env python3
"""Workflow-lint rules for runner labels (onepeek-infra docs/lld/ci-runners.md section 5.4).

Founder ruling 2026-11-15 (F694; orchestrator option A, provisional): every job of a private repo runs on our runners,
prod included, never on a GitHub-hosted runner. An unset runner, `github` or `onepeek` all mean our class; only the
public repos' own CI stays GitHub-hosted, because our runners never take a public repo's job (ci-runners.md section 11.6)
and public repos pay no hosted minutes. The one way to it from a shared workflow is the reserved runner value
`public-hosted`, which only a public repo passes.

  1. Public repos: a workflow that is not `on: workflow_call` never names `self-hosted` or an `onepeek-*` label; a
     `workflow_call` workflow of OnePeek/.github names labels only inside the exact `inputs.runner` mapping of section
     5.3 (PUBLIC_HEAD may stand in front of a light or fast form, never with the stateful label); no public workflow
     reads `vars.RUNNER`; every call of a shared or local reusable workflow passes `runner: public-hosted`, or the job
     would wait for a runner that never takes it. A fast job of those workflow_call workflows may use the shared dynamic
     form SHARED_DYNAMIC instead (T99: spot on the caller run's first attempt, on-demand on a re-run), with or without
     PUBLIC_HEAD in front. The one shard form SHARD_FORM (T356, decision 1489: ready.yml's `runner: shard` runs the
     summary on the shards' machine class, the default stays small) is read as the fast class, with or without
     PUBLIC_HEAD in front.
  2. Private repos: `runs-on` is one of the forms of section 5.3 (no other labels, no `ghr-*`, no GitHub-hosted label:
     the `github-only` form and .github/workflow-lint/github-only-jobs.yaml are retired); the text `public-hosted`
     appears nowhere. Exempt by name: onepeek-infra's ci-runner-canary.yml and ci-runner-image.yml, which name
     `onepeek-arm64` and `onepeek-arm64-canary` directly. A `pull_request` workflow may put the release guard
     RELEASE_GUARD in front of a light or fast form, so every job of a release pull request runs on `onepeek-arm64-od`
     (sandbox.md section 7f items 5 and 8, R-E0-6); the job keeps the class of the form behind it. Exactly that text,
     nowhere else. A private test job may use the dynamic form DYNAMIC (founder 2026-11-29: spot on the first attempt,
     on-demand on a re-run, the TEST_RUNNER variable forcing one), alone or behind RELEASE_GUARD; fast class.
  3. Every job that can run on `onepeek-*` sets `timeout-minutes`: at most 60 (fast, arm-build), 150 (stateful), or its
     named TIMEOUT_EXCEPTIONS entry. An expression (for example one that depends on an input) is read as its larger value,
     and only when it is made of `inputs.*` comparisons with a literal, `&&`, `||`, parentheses and bare integer
     literals; any other context, function or quoted value is refused, so no expression hides a larger limit.
  4. No `pull_request_target`; no `workflow_run` job on `onepeek-*`.
  5. Private repos: a workflow triggered by `push` to `dev` that calls release-ecs.yml with `environment: preprod` sets
     `deploy-from-dev: true`; deploying preprod from dev stays off until the launch switch-over (foundation-playbook §5.4).
  6. Every repo: a job's `services:` or `container:` `image:` names a digest (`@sha256:<64 hex>`), written on its own
     line as `image: <name>@sha256:<64 hex> # <tag>` (the form ci-image-bump.yml can move; YAML drops comments, so the
     raw line is read), so a moved tag cannot change a CI container; the weekly ci-image-bump.yml workflow moves the
     digests (foundation-playbook §12a slice 4 item 4). An image that is exactly one `${{ inputs.* }}` or
     `${{ matrix.* }}` expression passes: the caller names, and pins, the image.

  7. Every repo: a GitHub-hosted label (`ubuntu-*`, `macos-*`, `windows-*`) appears in a job's runs-on only as
     `ubuntu-latest` in a public repo: the whole runs-on of a job outside OnePeek/.github's workflow_call workflows, or
     inside PUBLIC_HEAD of one of those.

Usage: check_runner_labels.py --kind public|private --repo OnePeek/<name> [--list FILE] WORKFLOW_DIR
(--list is accepted and ignored: github-only-jobs.yaml is retired, and callers at older pins may still pass it.)
Exit status 1 when any rule is broken.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

EXEMPT = {("OnePeek/onepeek-infra", "ci-runner-canary.yml"), ("OnePeek/onepeek-infra", "ci-runner-image.yml")}
EXEMPT_LABELS = {"onepeek-arm64", "onepeek-arm64-canary"}
MAPPING_REPO = "OnePeek/.github"  # the only public repo whose workflow_call workflows may hold the mapping
PUBLIC_HOSTED = "public-hosted"  # the reserved runner value: only a public repo's own CI passes it
PUBLIC_HEAD = f"inputs.runner == '{PUBLIC_HOSTED}' && 'ubuntu-latest' || "
RELEASE_GUARD = "github.base_ref == 'release' && 'onepeek-arm64-od' || "
# The dynamic test form of a private repo (founder 2026-11-29; ci-runners.md section 5.3 and row R1): spot on the first
# attempt, on-demand on any re-run (spot_rerun.py's `gh run rerun --failed` raises run_attempt), unless the repo variable
# TEST_RUNNER forces `od` or `spot`; any other value, a typo included, keeps the dynamic choice, and an attempt that is
# not '1' lands on on-demand. The fast class (its limit); RELEASE_GUARD may stand in front of it.
DYNAMIC = ("vars.TEST_RUNNER == 'od' && 'onepeek-arm64-od' || vars.TEST_RUNNER == 'spot' && 'onepeek-arm64' || "
           "github.run_attempt == '1' && 'onepeek-arm64' || 'onepeek-arm64-od'")
# The shared dynamic form (T99, BR25; ci-runners.md section 5.3): a fast job of an OnePeek/.github workflow_call workflow
# runs on spot on the caller run's first attempt and on-demand on any re-run (spot_rerun.py raises run_attempt; in a
# called workflow github.run_attempt is the caller run's). canary keeps the canary class; no vars.* (rule 1). PUBLIC_HEAD
# may stand in front. The fast class (its limit).
SHARED_DYNAMIC = ("inputs.runner == 'canary' && 'onepeek-arm64-canary' || "
                  "github.run_attempt == '1' && 'onepeek-arm64' || 'onepeek-arm64-od'")
# The shard form (T356, decision 1489): the light form with one more value, `shard`, that picks the shards' class
# (onepeek-arm64), so a caller can move a light job beside its test shards while the default stays onepeek-arm64-small.
# Only in OnePeek/.github's workflow_call workflows; read as the fast class (its timeout limit).
SHARD_FORM = ("inputs.runner == 'canary' && 'onepeek-arm64-canary' || inputs.runner == 'shard' && 'onepeek-arm64' || "
              "'onepeek-arm64-small'")
HOSTED = re.compile(r"(?<![\w-])(?:ubuntu|macos|windows)-[\w.-]+")
STATEFUL = "onepeek-arm64-od"  # the stateful class: one plain label, whatever the runner input says
LIMITS = {"light": 30, "fast": 60, "arm-build": 60, "stateful": 150}
# Named exceptions to rule 3 (ci-runners.md section 5.4), by (repo, workflow, job): the sandbox run lock waits up to
# 80 minutes on the small class (sandbox.md section 7c item 4), under the spot reaper's 90-minute lifetime.
TIMEOUT_EXCEPTIONS = {
    ("OnePeek/onepeek-infra", "sandbox.yml", "lock"): 85,
    # The release-lock waits (foundation-playbook §5.4a "Waits that fit the runners"; ci-runners.md §5.4 rule 3), all
    # stateful, each under the on-demand lifetime of 180 less 20. Listed even where the class cap allows more, so the
    # limits test (scripts/check_lock_limits.py) reads the same entries.
    ("OnePeek/.github", "release-ecs.yml", "prepare"): 144,  # +7 for the image lookup (T356 S7), +2 for the event routes (T435)
    ("OnePeek/.github", "release-ecs.yml", "deploy"): 160,  # +20 for the watch after healthy and its notice (T411, finish-when)
    ("OnePeek/.github", "release-ecs.yml", "finish"): 160,  # the most a stateful job may use, the machine's 180 less 20: verify and finish in one job since REL-FAST-2; +10 for the delivery probe (T230); +15 for the API client, tag and notice steps (T356 S7); +3 for the lock code and +2 for the growth guard (T411); +6 for the old rules (T435)
    ("OnePeek/.github", "operate.yml", "lock"): 135,
    ("OnePeek/.github", "operate.yml", "unlock"): 60,
    ("OnePeek/.github", "release-lock.yml", "lock"): 135,
}
TOKEN = re.compile(r"\s*(?:(?P<op>&&|\|\||==|!=|\(|\))|(?P<input>inputs\.[A-Za-z_][\w-]*)|(?P<int>\d+)|(?P<str>'[^']*'))")


def _tokens(expr: str) -> list[tuple[str, str]] | None:
    """The expression's tokens, or None when it holds anything else (another context, a function, a float, ...)."""
    found, at = [], 0
    while at < len(expr.rstrip()):
        m = TOKEN.match(expr, at)
        if not m or m.end() == at:
            return None
        kind = m.lastgroup or ""
        found.append((kind, m.group(kind)))
        at = m.end()
    return found


def _parse(tokens: list[tuple[str, str]]) -> list[int] | None:
    """The integers an expression of `inputs.*` comparisons, `&&`, `||`, parentheses and integers can give, or None when
    it is not of that form. A comparison gives only true or false, so a quoted value or an integer inside one never
    counts; an integer or a quoted value anywhere else is a value it may give, and a quoted one is refused."""
    at = 0

    def peek() -> tuple[str, str]:
        return tokens[at] if at < len(tokens) else ("", "")

    def take() -> tuple[str, str]:
        nonlocal at
        token = peek()
        at += 1
        return token

    def either() -> list[int] | None:   # either := both ('||' both)*
        values = both()
        while values is not None and peek() == ("op", "||"):
            take()
            more = both()
            values = None if more is None else values + more
        return values

    def both() -> list[int] | None:   # both := atom ('&&' atom)*
        values = atom()
        while values is not None and peek() == ("op", "&&"):
            take()
            more = atom()
            values = None if more is None else values + more
        return values

    def atom() -> list[int] | None:   # atom := '(' either ')' | INT | inputs.x ('=='|'!=') (STR|INT)
        kind, text = take()
        if (kind, text) == ("op", "("):
            values = either()
            return values if values is not None and take() == ("op", ")") else None
        if kind == "int":
            return [int(text)]
        if kind == "input" and peek() in (("op", "=="), ("op", "!=")):
            take()
            return [] if take()[0] in ("str", "int") else None
        return None

    values = either()
    return values if values is not None and at == len(tokens) else None  # nothing may follow


def timeout_minutes(value: object) -> int | None:
    """A job's timeout-minutes as a number: an int as it is; an expression `${{ ... }}` of the allowed form (rule 3) as
    the largest integer it can give; anything else None (refused)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    m = re.fullmatch(r"\$\{\{(.*)\}\}", value.strip(), re.S) if isinstance(value, str) else None
    tokens = _tokens(m.group(1)) if m else None
    values = _parse(tokens) if tokens else None
    return max(values) if values else None


def _forms(var: str) -> dict[str, str]:
    """The exact runs-on expressions of section 5.3 for the light and fast classes, for `var` (inputs.runner or
    vars.RUNNER). Anything but `canary` (unset, `github`, `onepeek`, a typo) lands on our class: fail closed to our
    runners. The stateful class is the plain label STATEFUL (canary and every other value share it)."""
    def two(onepeek: str) -> str:
        return f"{var} == 'canary' && 'onepeek-arm64-canary' || '{onepeek}'"
    return {"light": two("onepeek-arm64-small"), "fast": two("onepeek-arm64")}


def _expr(value: object) -> str | None:
    """The expression inside `${{ ... }}` with single spaces, or None when runs-on is not exactly one expression."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"\$\{\{(.*)\}\}", value.strip(), re.S)
    return " ".join(m.group(1).split()) if m else None


def classify(runs_on: object, var: str, allow_public_head: bool = False, allow_release_guard: bool = False) -> str | None:
    """The job class when runs-on is one of the allowed forms, else None. STATEFUL alone is stateful. With
    allow_public_head (OnePeek/.github's workflow_call workflows) PUBLIC_HEAD may stand once in front of a light or fast
    form; with allow_release_guard (a private pull_request workflow) RELEASE_GUARD may; the class is the form's behind."""
    if runs_on == STATEFUL:
        return "stateful"
    expr = _expr(runs_on)
    if expr is None:
        return None
    if allow_public_head and expr.startswith(PUBLIC_HEAD):
        expr = expr[len(PUBLIC_HEAD):]
    elif allow_release_guard and expr.startswith(RELEASE_GUARD):
        expr = expr[len(RELEASE_GUARD):]
    if var == "vars.RUNNER" and expr == DYNAMIC:
        return "fast"
    if var == "inputs.runner" and allow_public_head and expr in (SHARED_DYNAMIC, SHARD_FORM):
        return "fast"
    for cls, form in _forms(var).items():
        if expr == form:
            return cls
    return None


def _strip_runs_on(node: object) -> object:
    if isinstance(node, dict):
        return {k: _strip_runs_on(v) for k, v in node.items() if k != "runs-on"}
    if isinstance(node, list):
        return [_strip_runs_on(v) for v in node]
    return node


def _triggers(doc: dict) -> dict:
    on = doc.get("on", doc.get(True, {}))  # YAML 1.1 reads the key `on` as True
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {k: None for k in on}
    return on or {}


def _pushes_dev(triggers: dict) -> bool:
    if "push" not in triggers:
        return False
    push = triggers["push"] or {}
    branches = push.get("branches") if isinstance(push, dict) else None
    return branches is None or "dev" in branches or "*" in branches or "**" in branches


def hosted_ok(ro: object, kind: str, public_callable: bool) -> bool:
    """Rule 7: where a GitHub-hosted label may stand. Only `ubuntu-latest`, only in a public repo: as the whole runs-on
    of a job outside OnePeek/.github's workflow_call workflows, or inside PUBLIC_HEAD of one of those."""
    text = ro if isinstance(ro, str) else json.dumps(ro)
    found = HOSTED.findall(text)
    if not found:
        return True
    if kind != "public" or found != ["ubuntu-latest"]:
        return False
    if public_callable:
        expr = _expr(ro)
        return expr is not None and expr.startswith(PUBLIC_HEAD)
    return ro == "ubuntu-latest"


def _reusable_call(uses: str) -> bool:
    return uses.startswith(("OnePeek/.github/.github/workflows/", "./.github/workflows/"))


def check_file(path: Path, kind: str, repo: str) -> list[str]:
    errors: list[str] = []
    name = path.name
    where = f"{repo}:{name}"
    text = path.read_text()
    doc = yaml.safe_load(text) or {}
    triggers = _triggers(doc)
    callable_ = "workflow_call" in triggers
    if "pull_request_target" in triggers:
        errors.append(f"{where}: rule 4: pull_request_target is not allowed.")
    jobs = doc.get("jobs") or {}
    if kind == "private" and _pushes_dev(triggers):
        for job_id, job in jobs.items():
            uses, given = str(job.get("uses", "")), job.get("with") or {}
            if "/release-ecs.yml@" in uses and given.get("environment") == "preprod" and given.get("deploy-from-dev") is not True:
                errors.append(f"{where}: job {job_id}: rule 5: a push to dev deploys preprod only with deploy-from-dev: true, "
                              "which stays off until the launch switch-over (foundation-playbook §5.4).")
    if kind == "public":
        for job_id, job in jobs.items():
            given = (job.get("with") or {}).get("runner")
            # A shared workflow_call workflow calling another forwards its caller's value as is (T356 S7: release-ecs.yml
            # calls build-image.yml); the job runs for the private caller, which the nested workflow maps itself.
            forwards = callable_ and given == "${{ inputs.runner }}"
            if _reusable_call(str(job.get("uses", ""))) and given != PUBLIC_HOSTED and not forwards:
                errors.append(f"{where}: job {job_id}: rule 1: a public repo passes runner: {PUBLIC_HOSTED} to every shared "
                              f"workflow (our runners never take a public repo's job), got {given!r}.")
        errors += _public(where, name, doc, jobs, callable_)
    elif PUBLIC_HOSTED in text:
        errors.append(f"{where}: rule 2: {PUBLIC_HOSTED!r} is reserved for the public repos' own CI; a private repo's jobs "
                      "run on our runners only (founder ruling 2026-11-15).")
    for job_id, job in jobs.items():
        for image in _job_images(job):
            if CALLER_IMAGE.fullmatch(image.strip()):
                continue
            if not DIGEST.search(image):
                errors.append(f"{where}: job {job_id}: rule 6: the CI container image {image!r} is not pinned by digest "
                              "(@sha256:<64 hex>, tag in a comment); ci-image-bump.yml moves the digest weekly.")
            elif not _every_line_movable(text, image):
                errors.append(f"{where}: job {job_id}: rule 6: the CI container image {image!r} needs its tag in a comment "
                              "on its own line, `image: <name>@sha256:<64 hex> # <tag>`, or ci-image-bump.yml cannot move it.")
    for job_id, job in jobs.items():
        if "runs-on" not in job:
            continue
        ro = job["runs-on"]
        label = f"{where}: job {job_id}"
        public_callable = kind == "public" and callable_ and repo == MAPPING_REPO
        if not hosted_ok(ro, kind, public_callable):
            errors.append(f"{label}: rule 7: runs-on {ro!r} names a GitHub-hosted runner; every job runs on our runners "
                          "(founder ruling 2026-11-15), except a public repo's own CI on ubuntu-latest.")
            continue
        if kind == "public":
            cls = classify(ro, "inputs.runner", True) if public_callable else None
            if public_callable and cls is None:
                errors.append(f"{label}: rule 1: runs-on in OnePeek/.github's workflow_call workflows must be a mapping "
                              "form of section 5.3.")
                continue
            if callable_ and not public_callable and _names_runner(ro):
                errors.append(f"{label}: rule 1: only OnePeek/.github's workflow_call workflows hold the runner mapping.")
                continue
        else:
            cls = classify(ro, "vars.RUNNER", False, allow_release_guard="pull_request" in triggers)
            if cls is None and (repo, name) in EXEMPT:
                # An exempt workflow names the labels directly, or through a matrix of only those labels.
                matrix = ((job.get("strategy") or {}).get("matrix") or {}).get("runner")
                if ro in EXEMPT_LABELS or (ro == "${{ matrix.runner }}" and isinstance(matrix, list) and matrix
                                           and set(matrix) <= EXEMPT_LABELS):
                    cls = "fast"
            if cls is None:
                errors.append(f"{label}: rule 2: runs-on {ro!r} is not one of the forms of ci-runners.md section 5.3.")
                continue
        if cls is not None and _names_runner(ro):
            limit = TIMEOUT_EXCEPTIONS.get((repo, name, job_id), LIMITS[cls])
            tm = timeout_minutes(job.get("timeout-minutes"))
            if tm is None or tm > limit:
                errors.append(f"{label}: rule 3: timeout-minutes must be a number of at most {limit}, got {job.get('timeout-minutes')!r}.")
            if "workflow_run" in triggers:
                errors.append(f"{label}: rule 4: a workflow_run workflow must not run jobs on onepeek-*.")
    return errors


DIGEST = re.compile(r"@sha256:[0-9a-f]{64}(?![0-9a-f])")
# The line form ci-image-bump.yml moves: scripts/bump_ci_images.py LINE, the same pattern (a test keeps them equal).
PIN_LINE = re.compile(
    r"^(?P<head>\s*(?:-\s*)?(?:image|container):\s*)(?P<q>['\"]?)(?P<name>[^\s'\"@#]+)@(?P<digest>sha256:[0-9a-f]{64})(?P=q)"
    r"(?P<gap>\s+)#\s*(?P<comment>.*?)\s*$")
CALLER_IMAGE = re.compile(r"\$\{\{\s*(?:inputs|matrix)\.[\w.-]+\s*\}\}")


def _every_line_movable(text: str, image: str) -> bool:
    """Each `image:`/`container:` line that writes this image is in the movable line form with a tag as the comment's first
    word (checked per line: a badly written line fails even when the same name@digest appears correctly elsewhere), and at
    least one such line exists."""
    keyed = re.compile(r"^\s*(?:-\s*)?(?:image|container):")
    lines = [raw for raw in text.splitlines() if keyed.match(raw) and image in raw]
    if not lines:
        return False
    for raw in lines:
        m = PIN_LINE.match(raw)
        if not (m and m["comment"].split() and m["comment"].split()[0].rsplit(":", 1)[-1]):
            return False
    return True


def _job_images(job: dict) -> list[str]:
    """Every image a job runs as a container: `container` (a string or a mapping with `image`) and each `services` entry."""
    found: list[object] = []
    container = job.get("container")
    found.append(container.get("image") if isinstance(container, dict) else container)
    services = job.get("services")
    for svc in (services.values() if isinstance(services, dict) else []):
        found.append(svc.get("image") if isinstance(svc, dict) else None)
    return [i if isinstance(i, str) else json.dumps(i) for i in found if i is not None]


def _names_runner(ro: object) -> bool:
    return bool(re.search(r"self-hosted|onepeek-|ghr-|vars\.RUNNER", json.dumps(ro)))


def _public(where: str, name: str, doc: dict, jobs: dict, callable_: bool) -> list[str]:
    errors: list[str] = []
    for job_id, job in jobs.items():
        ro = job.get("runs-on")
        if ro is None or not _names_runner(ro):
            continue
        if not callable_:
            errors.append(f"{where}: job {job_id}: rule 1: a workflow that is not workflow_call never names self-hosted or onepeek-* labels.")
        elif "vars.RUNNER" in json.dumps(ro) or classify(ro, "inputs.runner", True) is None:
            errors.append(f"{where}: job {job_id}: rule 1: runs-on may name onepeek-* labels only inside the exact inputs.runner mapping.")
    rest = json.dumps(_strip_runs_on(doc), default=str)
    if "vars.RUNNER" in rest:
        errors.append(f"{where}: rule 1: no public workflow reads vars.RUNNER.")
    if re.search(r"self-hosted|onepeek-arm64", rest):
        errors.append(f"{where}: rule 1: onepeek-* and self-hosted labels may appear only in runs-on.")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kind", choices=["public", "private"], required=True)
    ap.add_argument("--repo", required=True, help="OnePeek/<name>")
    ap.add_argument("--list", type=Path, help="ignored: github-only-jobs.yaml is retired (founder ruling 2026-11-15)")
    ap.add_argument("dir", type=Path)
    a = ap.parse_args(argv)
    errors: list[str] = []
    for p in sorted([*a.dir.glob("*.yml"), *a.dir.glob("*.yaml")]):
        errors += check_file(p, a.kind, a.repo)
    for e in errors:
        print(f"::error::{e}")
    if not errors:
        print("runner labels: ok")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
