"""For the tests: a workflow step that uses the release-lock action, as the script the runner would run (T411)."""
from __future__ import annotations

import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / "actions/release-lock"
USES = "./_gh/actions/release-lock"
ACTION = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
LOCK_SH = (ACTION_DIR / "lock.sh").read_text(encoding="utf-8")


def script_of(step: dict) -> str:
    """The step's own `run`; for a step that uses the lock action, action.yml's script with the action's environment
    exported: every literal or defaulted input, and every constant. An input the workflow fills from an expression is
    left to the test's environment, under the name action.yml gives it."""
    if step.get("uses") != USES:
        return step["run"]
    given = step.get("with") or {}
    unknown = set(given) - set(ACTION["inputs"])
    assert not unknown, f"inputs action.yml does not have: {unknown}"
    inner = ACTION["runs"]["steps"][0]
    lines = [f"export GITHUB_ACTION_PATH={shlex.quote(str(ACTION_DIR))}"]
    for name, value in inner["env"].items():
        text = str(value)
        if text.startswith("${{ inputs.") and text.count("${{") == 1 and text.endswith("}}"):
            key = text[len("${{ inputs."):-2].strip()
            text = str(given.get(key, ACTION["inputs"][key].get("default", "")))
        if "${{" not in text:
            lines.append(f"export {name}={shlex.quote(text)}")
    return "\n".join(lines) + "\n" + inner["run"]


def fetches_code(step: dict) -> bool:
    """A step that only puts the lock's code into _gh: a checkout, or the copy the take's job passed on. It changes
    nothing outside the workspace, so in the job that ends the lock it runs whatever happened before it."""
    with_ = step.get("with") or {}
    checkout = str(step.get("uses", "")).startswith("actions/checkout@") and with_.get("path") == "_gh"
    return (checkout and "actions/release-lock" in str(with_.get("sparse-checkout", ""))) or "LOCK_CODE" in (step.get("env") or {})


def link_gh(root: Path) -> None:
    """The _gh checkout of a job, in a test's directory."""
    (root / "_gh").symlink_to(ROOT, target_is_directory=True)
