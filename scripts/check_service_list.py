"""Keep operate.yml in step with the services file (delivery-pipelines.md UC-DEL-002).

  check_service_list.py --services-file <services.<env>.yaml> [--write]

Fails if the `service` choice list in .github/workflows/operate.yml is not `all` plus the services file's
long-running services, in file order. `--write` regenerates the list. It also fails if the task-definition
render function differs between release-ecs.yml and operate.yml (one function, delivery-pipelines §5), or if a workflow
does not use the one release lock (foundation-playbook §5.4, §5.4a; T411): actions/release-lock/lock.sh is the only place
that defines a lock function, the put-back or the stability wait, and every caller reads it from OnePeek/.github at its
own commit (job.workflow_sha), as the action or by sourcing the file.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ONE_OFF = {"migration", "operator", "function"}
LIST = re.compile(r"(# service-list begin\n\s*options: )\[[^\]]*\](\n\s*# service-list end)")
BLOCK = re.compile(r"# --- render-taskdef begin[^\n]*\n(.*?)# --- render-taskdef end ---", re.S)
DEFINES = re.compile(r"^[ \t]*(\w+)\(\) *\{", re.M)
PASTED = re.compile(r"# --- (release-lock|stable-wait) begin")
ACTION = "./_gh/actions/release-lock"
SOURCE = ". _gh/actions/release-lock/lock.sh"
LOCK_CALLERS = ("release-ecs.yml", "operate.yml", "release-lock.yml")


def long_running(doc: dict) -> list[str]:
    return [n for n, s in doc["services"].items() if not set(s.get("triggers", [])) <= ONE_OFF]


def blocks(text: str, marker: re.Pattern[str] = BLOCK) -> list[str]:
    return [re.sub(r"^\s+", "", b, flags=re.M) for b in marker.findall(text)]


def one_lock(workflows: Path, lock: Path) -> list[str]:
    """No workflow holds a pasted copy of a lock function, and every step that calls one reads the one copy."""
    names = DEFINES.findall(lock.read_text(encoding="utf-8"))
    problems = [f"{lock} defines {n} more than once" for n in sorted({n for n in names if names.count(n) > 1})]
    calls = re.compile(r"(?:^|[\s;|&(!])(" + "|".join(map(re.escape, sorted(set(names)))) + r")(?=[\s;|&)]|$)", re.M)
    used: set[str] = set()
    for path in sorted(workflows.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        problems += [f"{path.name} holds a pasted {m} block; use {ACTION}" for m in sorted(set(PASTED.findall(text)))]
        problems += [f"{path.name} defines {n}, which belongs in {lock} only" for n in sorted(set(DEFINES.findall(text)) & set(names))]
        for job_id, job in ((yaml.safe_load(text) or {}).get("jobs") or {}).items():
            fetched = False
            for step in job.get("steps") or []:
                with_, uses, run = step.get("with") or {}, str(step.get("uses", "")), str(step.get("run", ""))
                where = f"{path.name} job {job_id}, step {step.get('name') or uses!r}"
                if uses.startswith("actions/checkout@") and with_.get("path") == "_gh":
                    fetched = (with_.get("repository") == "OnePeek/.github" and with_.get("ref") == "${{ job.workflow_sha }}"
                               and "actions/release-lock" in str(with_.get("sparse-checkout", "")).split()) or fetched
                code = "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))
                action, sources, called = "release-lock" in uses, SOURCE in code, calls.search(code)
                if action and uses != ACTION:
                    problems.append(f"{where}: uses {uses}, not {ACTION}")
                if called and (not sources or code.index(SOURCE) > called.start()):
                    problems.append(f"{where}: calls {called.group(1)} without '{SOURCE}' before it")
                if action or sources:
                    used.add(path.name)
                    if not fetched:
                        problems.append(f"{where}: no earlier checkout of OnePeek/.github's actions/release-lock at job.workflow_sha into _gh")
    return problems + [f"{f} does not use the release lock" for f in LOCK_CALLERS if f not in used]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--services-file", type=Path)
    ap.add_argument("--workflows", type=Path, default=Path(".github/workflows"))
    ap.add_argument("--lock", type=Path, default=Path("actions/release-lock/lock.sh"))
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    operate = args.workflows / "operate.yml"
    text = operate.read_text(encoding="utf-8")
    problems: list[str] = []
    if args.services_file:
        wanted = "[" + ", ".join(["all", *long_running(yaml.safe_load(args.services_file.read_text(encoding="utf-8")))]) + "]"
        if not LIST.search(text):
            problems.append("operate.yml has no service-list markers")
        elif args.write:
            operate.write_text(LIST.sub(lambda m: m.group(1) + wanted + m.group(2), text), encoding="utf-8")
        elif LIST.search(text).group(0).split("options: ")[1].split("\n")[0] != wanted:
            problems.append(f"operate.yml service list has drifted from the services file; expected {wanted}")
    release_text = (args.workflows / "release-ecs.yml").read_text(encoding="utf-8")
    rel = blocks(release_text)
    ops = blocks(text)
    if not rel or not ops:
        problems.append("a render-taskdef block is missing")
    elif any(b != rel[0] for b in rel + ops):
        problems.append("the render-taskdef function differs between release-ecs.yml and operate.yml")
    problems += one_lock(args.workflows, args.lock)
    for p in problems:
        print("::error::" + p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
