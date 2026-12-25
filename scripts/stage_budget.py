#!/usr/bin/env python3
"""The growth guard (T411): says when a stage of this run took longer than its budget. It reports, it never gates.

ready.yml (input `budgets`) and release-notify.yml run it as a last step of a job that already exists:

    BUDGETS=.github/stage-budgets.yaml GH_TOKEN=<actions: read> python3 -I stage_budget.py

BUDGETS is a flat YAML file, one line per job or step, in minutes (m) or seconds (s):

    # .github/stage-budgets.yaml
    tests: 6m                                   # a job, as the run's jobs list shows it
    release / deploy: 10m                       # a job of a reusable workflow
    "release / deploy / Wait: stable": 240s     # one step of it; quote a name that holds `: ` or ` #`

A name matches a job as in reuse_green.py: the job `g`, `g / ...` (a reusable workflow) and `g (...` (a matrix leg);
else it is `<job> / <exact step name>`. With several matches the longest one counts. A job's time runs from its start on
a machine to its end, so waiting for a machine is not counted. A job or step that was skipped or still runs (this one)
is not checked, and a budget line with no match in this run is listed in the log only: one file serves every workflow of
the repository.

It reads this run attempt's jobs (one API call, two above 100 jobs). Over budget: one ::warning:: and one row of a table
in the run summary each, and output `line` for the release notice (notify_release.py, BUDGET_LINE). No file, no
`actions: read`, an API error or any other error: it prints "not checked" and why. The exit status is always 0.
Standard library only.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
import urllib.request

API_TIMEOUT = 4  # seconds per call, at most two calls: the step stays under 10 s
PAGES = 2
LINE = re.compile(r"""(?:"(?P<dq>[^"]+)"|'(?P<sq>[^']+)'|(?P<bare>[^\s"'#].*?))\s*:\s+(?P<n>[0-9]{1,5})(?P<unit>[ms])\s*(?:\s#.*)?""",
                  re.ASCII)


def parse(text: str) -> tuple[dict[str, int], list[int]]:
    """({job or step name: budget in seconds}, [numbers of the lines it cannot read])."""
    budgets: dict[str, int] = {}
    bad = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#") or line == "---":
            continue
        m = LINE.fullmatch(line)
        if not m:
            bad.append(number)
            continue
        budgets[m["dq"] or m["sq"] or m["bare"]] = int(m["n"]) * (60 if m["unit"] == "m" else 1)
    return budgets, bad


def fetch_jobs(env: dict) -> list:
    """This run attempt's jobs; raises on any API error (main reports it)."""
    jobs: list = []
    for page in range(1, PAGES + 1):
        url = "%s/repos/%s/actions/runs/%s/attempts/%s/jobs?per_page=100&page=%d" % (
            env.get("GITHUB_API_URL") or "https://api.github.com", env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"],
            env.get("GITHUB_RUN_ATTEMPT") or "1", page)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + env["GH_TOKEN"],
                                                       "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=API_TIMEOUT) as answer:
            data = json.load(answer)
        jobs += data["jobs"]
        if len(jobs) >= data["total_count"]:
            break
    return jobs


def seconds(item: dict) -> int | None:
    """How long a finished job or step ran; None when it was skipped, still runs or has no times."""
    if item.get("status") != "completed" or item.get("conclusion") == "skipped":
        return None
    try:
        start, end = (datetime.datetime.fromisoformat(str(item[k]).replace("Z", "+00:00"))
                      for k in ("started_at", "completed_at"))
    except (KeyError, ValueError):
        return None
    return max(int((end - start).total_seconds()), 0)


def is_job(name: str, key: str) -> bool:
    return name == key or name.startswith((key + " / ", key + " ("))


def matching(key: str, jobs: list) -> list:
    """The jobs the budget line names, else the steps it names."""
    found = [j for j in jobs if is_job(str(j.get("name", "")), key)]
    if found:
        return found
    parts = key.split(" / ")
    for i in range(1, len(parts)):  # a job name and a step name may both hold " / "
        job, step = " / ".join(parts[:i]), " / ".join(parts[i:])
        found += [s for j in jobs if is_job(str(j.get("name", "")), job)
                  for s in j.get("steps") or [] if s.get("name") == step]
    return found


def check(budgets: dict[str, int], jobs: list) -> tuple[list[tuple[str, int, int]], list[str]]:
    """([(name, took, budget)] of every finished stage with a budget, [names with no finished match in this run])."""
    rows, absent = [], []
    for key, budget in budgets.items():
        times = [t for t in map(seconds, matching(key, jobs)) if t is not None]
        if times:
            rows.append((key, max(times), budget))
        else:
            absent.append(key)
    return rows, absent


def shown(value: int) -> str:
    return "%dm %02ds" % divmod(value, 60)


def append(target: str | None, text: str) -> None:
    if target:
        with open(target, "a", encoding="utf-8") as f:
            f.write(text)


def report(env: dict) -> None:
    path = env.get("BUDGETS", "")
    if not os.path.isfile(path):
        print(f"stage-budget: not checked: no file {path or '(BUDGETS is empty)'}.")
        return
    with open(path, encoding="utf-8") as f:
        budgets, bad = parse(f.read())
    for number in bad:
        print(f"::warning::stage-budget: {path} line {number} is not `<job or step>: <n>m` (or `<n>s`): not checked.")
    if not budgets:
        print(f"stage-budget: not checked: {path} holds no budget.")
        return
    try:
        jobs = fetch_jobs(env)
    except Exception as e:  # noqa: BLE001 - a report never fails the job
        code = getattr(e, "code", None)
        why = f"HTTP {code}; the job needs actions: read" if code in (401, 403, 404) else e.__class__.__name__
        print(f"stage-budget: not checked: this run's jobs cannot be read ({why}).")
        return
    rows, absent = check(budgets, jobs)
    for name, took, budget in rows:
        print(f"stage-budget: {name}: {shown(took)} of {shown(budget)}")
    if absent:
        print("stage-budget: no finished job or step in this run: " + "; ".join(absent))
    over = [r for r in rows if r[1] > r[2]]
    if not over:
        return
    for name, took, budget in over:
        print(f"::warning::stage-budget: {name} took {shown(took)}, over its budget of {shown(budget)}".replace("%", "%25"))
    cell = lambda name: name.replace("|", "\\|")  # noqa: E731
    append(env.get("GITHUB_STEP_SUMMARY"), "\n| Over its time budget (does not block) | Took | Budget |\n|---|---|---|\n"
           + "".join(f"| {cell(n)} | {shown(t)} | {shown(b)} |\n" for n, t, b in over))
    append(env.get("GITHUB_OUTPUT"),
           "line=" + "; ".join(f"{n} {shown(t)} (budget {shown(b)})" for n, t, b in over) + "\n")


def main(env: dict | None = None) -> int:
    try:
        report(dict(os.environ) if env is None else env)
    except Exception as e:  # noqa: BLE001 - a report never fails the job
        print(f"stage-budget: not checked: {e.__class__.__name__}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
