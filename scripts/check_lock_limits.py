#!/usr/bin/env python3
"""The limits test of the release-lock waits (onepeek-docs architecture/lld/infra/foundation-playbook.md §5.4a "Waits
that fit the runners"; ci-runners.md §5.4 rule 3).

  check_lock_limits.py --infra-config <onepeek-infra config/ci.yaml> [--workflows .github/workflows]

Fails when, for any waiting job of the shared workflows:
  - its job limit is below its wait cap plus its other steps' limits, or above its TIMEOUT_EXCEPTIONS entry or its
    class's lint cap. The steps' limits are read from their own `timeout-minutes`; the table adds only what no step
    limit bounds (`untimed`). A waiting step with its own limit counts with that limit, which must hold its wait cap and
    the work after the wait in the same step (`inner`, the put-back);
  - its job limit is above its class's reaper lifetime less 20 minutes, read from onepeek-infra config/ci.yaml
    (runner.max_lifetime_minutes; on-demand for stateful, spot for every other class; the class from the job's runs-on
    mapping, as the lint reads it);
  - the wait cap the workflow sets is not the one in the table, or its re-mint interval is not below the shortest
    credential lifetime it holds (1 hour: the OIDC role session and the App installation token);
  - a job that waits (uses actions/release-lock in mode take, release or put-back, or runs lock_take, lock_finish or
    lock_freeze from its lock.sh) is missing from the table below, which this test holds as data.
Run by this repo's pull requests (workflow-lint service-list, with onepeek-infra at dev as _infra) and by
ship_change_set.py before it merges a pin move of these workflows.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_runner_labels import LIMITS, MAPPING_REPO, TIMEOUT_EXCEPTIONS, classify, timeout_minutes  # noqa: E402

CREDENTIAL_MINUTES = 60  # a deploy role's OIDC session and an App installation token (playbook §5.4a)
BOOT_AND_IDLE = 20  # the reaper lifetime less 20 minutes for boot and an idle machine
WAITING = ("lock_take", "lock_finish", "lock_freeze")  # lock_freeze waits for a live infra.json holder (§5.4a "Freeze and thaw")
# Every waiting job (playbook §5.4a "Every wait and its limit"), in minutes: its wait cap and the workflow env that sets
# it; `inner`, the work after the wait inside the waiting step (the put-back, 20); and `untimed`, what the steps that set
# no `timeout-minutes` may take. Every other step limit is read from the workflow. `cap_env` is None where no wait is capped.
TABLE: dict[tuple[str, str], dict] = {
    ("release-ecs.yml", "prepare"): {"cap": 120, "cap_env": "LOCK_WAIT_CAP_SECONDS", "inner": 0, "untimed": 15},  # order check, take, version
    # deploy only frees a record that has ended, which never waits (cap 0); its row holds the job's limit to the migrate
    # wait (15), the rollout wait (45) and every other step's limit. `either`: two steps that never run in one release (the
    # backend migrates, the web app has assets); the larger one counts.
    ("release-ecs.yml", "deploy"): {"cap": 0, "cap_env": None, "inner": 0, "untimed": 6,
                                    "either": ("Verify, render, register and run the migrate task", "Copy /app/dist/assets")},
    ("release-ecs.yml", "put-back"): {"cap": 15, "cap_env": "LOCK_MIGRATE_WAIT_SECONDS", "inner": 20, "untimed": 5},
    ("operate.yml", "lock"): {"cap": 120, "cap_env": "LOCK_WAIT_CAP_SECONDS", "inner": 0, "untimed": 15},
    ("operate.yml", "unlock"): {"cap": 15, "cap_env": "LOCK_MIGRATE_WAIT_SECONDS", "inner": 20, "untimed": 0},
    ("release-lock.yml", "lock"): {"cap": 120, "cap_env": "LOCK_WAIT_CAP_SECONDS", "inner": 0, "untimed": 15},
}


def lifetimes(infra_config: Path) -> dict[str, int]:
    """The reaper's machine lifetimes by capacity, from onepeek-infra config/ci.yaml."""
    doc = yaml.safe_load(infra_config.read_text(encoding="utf-8"))
    life = doc["runner"]["max_lifetime_minutes"]
    return {"spot": int(life["spot"]), "on-demand": int(life["on-demand"])}


LOCK_ACTION = "actions/release-lock"
NO_WAIT_MODES = {"phase"}  # the action's one mode that never waits; a mode this test cannot read counts as waiting


def waits(step: dict) -> bool:
    """A step that uses the lock action in a waiting mode (take, release, put-back), or calls a waiting lock function."""
    if str(step.get("uses", "")).split("@")[0].endswith(LOCK_ACTION):
        return (step.get("with") or {}).get("mode") not in NO_WAIT_MODES
    code = str(step.get("run", ""))
    return any(re.search(r"(^|[\s;|&(])" + w + r"\b", code) for w in WAITING)


def waiting_jobs(doc: dict) -> list[str]:
    """Jobs with a step that waits."""
    return [job_id for job_id, job in (doc.get("jobs") or {}).items() if any(waits(s) for s in job.get("steps") or [])]


def step_limits(job: dict, row: dict) -> tuple[int, list[str]]:
    """The minutes a job's steps may take: each waiting step's own limit (or its cap plus `inner` when it sets none),
    every other step's limit, and the row's `untimed`; with the problems of a waiting step's own limit."""
    total, problems = row["untimed"], []
    for step in job.get("steps") or []:
        own = timeout_minutes(step.get("timeout-minutes")) if "timeout-minutes" in step else None
        if "timeout-minutes" in step and own is None:
            problems.append(f"step {step.get('name') or step.get('uses')!r}: no readable timeout-minutes ({step['timeout-minutes']!r}).")
        if waits(step):
            need = row["cap"] + row["inner"]
            if own is not None and own < need:
                problems.append(f"step {step.get('name')!r}: timeout-minutes {own} is below its wait cap {row['cap']} plus {row['inner']} after it.")
            total += own if own is not None else need
        elif own is not None:
            total += own
    either = [timeout_minutes(s.get("timeout-minutes")) or 0 for s in job.get("steps") or []
              if row.get("either") and str(s.get("name", "")).startswith(row["either"])]
    if len(either) == 2:
        total -= min(either)
    return total, problems


def check(workflows: Path, life: dict[str, int], table: dict | None = None) -> list[str]:
    table = TABLE if table is None else table
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(workflows.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        env = doc.get("env") or {}
        for job_id in waiting_jobs(doc):
            key = (path.name, job_id)
            seen.add(key)
            where = f"{path.name} job {job_id}"
            if key not in table:
                problems.append(f"{where} waits for a release lock but is missing from the limits table (playbook §5.4a).")
                continue
            row, job = table[key], doc["jobs"][job_id]
            limit = timeout_minutes(job.get("timeout-minutes"))
            cls = classify(job.get("runs-on", ""), "inputs.runner", True)
            if limit is None or cls is None:
                problems.append(f"{where}: no readable timeout-minutes or runs-on class ({job.get('timeout-minutes')!r}, {cls!r}).")
                continue
            set_cap = env.get(row["cap_env"]) if row["cap_env"] else row["cap"] * 60
            if str(set_cap) != str(row["cap"] * 60):
                problems.append(f"{where}: {row['cap_env']} is {set_cap!r}, but its wait cap is {row['cap']} minutes ({row['cap'] * 60}).")
            steps, step_problems = step_limits(job, row)
            problems += [f"{where}: {p}" for p in step_problems]
            if limit < steps:
                problems.append(f"{where}: timeout-minutes {limit} is below its wait cap and its other steps' limits, {steps} in all.")
            exception = TIMEOUT_EXCEPTIONS.get((MAPPING_REPO, path.name, job_id))
            if exception is None:
                problems.append(f"{where}: not a named TIMEOUT_EXCEPTIONS entry (ci-runners.md §5.4 rule 3).")
            elif limit > exception:
                problems.append(f"{where}: timeout-minutes {limit} is above its TIMEOUT_EXCEPTIONS entry {exception}.")
            if limit > LIMITS.get(cls, 0):
                problems.append(f"{where}: timeout-minutes {limit} is above the {cls} lint cap {LIMITS.get(cls)}.")
            lifetime = life["on-demand"] if cls == "stateful" else life["spot"]
            if limit > lifetime - BOOT_AND_IDLE:
                problems.append(f"{where}: timeout-minutes {limit} is above the {cls} reaper lifetime {lifetime} less {BOOT_AND_IDLE}.")
        if waiting_jobs(doc):
            remint = env.get("LOCK_REMINT_SECONDS")
            if remint is None or not str(remint).isdigit() or int(remint) >= CREDENTIAL_MINUTES * 60:
                problems.append(f"{path.name}: LOCK_REMINT_SECONDS {remint!r} is not below the shortest credential lifetime ({CREDENTIAL_MINUTES * 60} s).")
    for key in sorted(set(table) - seen):
        problems.append(f"{key[0]} job {key[1]} is in the limits table but does not wait (or is gone).")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--infra-config", type=Path, required=True, help="onepeek-infra config/ci.yaml")
    ap.add_argument("--workflows", type=Path, default=Path(".github/workflows"))
    args = ap.parse_args(argv)
    problems = check(args.workflows, lifetimes(args.infra_config))
    for p in problems:
        print("::error::" + p)
    if not problems:
        print("release-lock limits: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
