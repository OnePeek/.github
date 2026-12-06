"""Fail when a repo depends on a pull-request preview of an @onepeek/* package (decision 146).

Two modes (onepeek-docs standards/branching-and-delivery.md §4 "Preview packages", T112):
- dev (pull requests into dev, the default): only a pull-request preview (0.0.0-pr<N>.<sha>, dist-tag pr-<N>) fails;
  `-next` and `-dev.` builds are allowed, because dev deploys only preprod. Each one the release mode would refuse is
  printed as a warning, so it shows on the dev pull request before the release one goes red (T262).
- release (pull requests into release, the promotion): any prerelease of @onepeek/* fails (a SemVer prerelease part,
  or a dist-tag other than `latest`): the producers are released first and dev pins their stable versions.
The mode is `--mode dev|release`; without it, GITHUB_BASE_REF == release (a pull request into release) means release.
The lockfile is the primary source (what is really installed); package.json (every dependency section, overrides,
resolutions, pnpm.*, aliases, catalogs) and pnpm-workspace.yaml are checked too, so a bad spec fails before a lockfile exists.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies",
            "overrides", "resolutions", "pnpm", "catalog", "catalogs")
SPEC = re.compile(r"(?<![\w-])pr-\d+(?![\w-])|-pr\d+(?!\d)")  # dist-tag spec "pr-12" or a preview version 0.0.0-pr12.abc
# Release mode: a SemVer prerelease part (1.0.0-next.x, 0.3.1-dev.abc, 0.0.0-pr12.x) or a dist-tag spec other than latest.
PRERELEASE = re.compile(r"(?<![\w.])\d+\.\d+\.\d+-[0-9A-Za-z]")
DIST_TAG = re.compile(r"^(?:npm:@onepeek/[^@\s]+@)?([A-Za-z][\w.-]*)$")
NOT_TAGS = ("latest", "workspace", "catalog", "file", "link", "portal", "patch", "github", "git", "http", "https")
LOCKFILES = ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "npm-shrinkwrap.json")
SKIP_DIRS = {"node_modules", ".git"}
OWN_FIELD = re.compile(r'"?(version|specifier|resolved|resolution|tarball)"?\s*:')


def _walk(node: object):
    if isinstance(node, dict):
        for name, spec in node.items():
            if isinstance(spec, str):
                yield name, spec
            else:
                yield from _walk(spec)


def _hit(text: str, release: bool) -> bool:
    """Does this spec or lockfile text name a forbidden version? In release mode a peer suffix `(react@19.0.0-rc.1)` is not ours."""
    if not release:
        return bool(SPEC.search(text))
    text = text.split("(", 1)[0]
    if SPEC.search(text) or PRERELEASE.search(text):
        return True
    value = re.split(r":\s+", text.strip())[-1].strip(" '\",")  # the value of a `key: value` line, or the spec itself
    tag = DIST_TAG.match(value)
    return bool(tag) and tag.group(1) not in NOT_TAGS


def _bad(name: str, spec: str, release: bool = False) -> bool:
    return ("@onepeek/" in name or "@onepeek/" in spec) and _hit(spec, release)


def check_package_json(path: Path, release: bool = False) -> list[str]:
    data = json.loads(path.read_text())
    return [f"{path}: {name} -> {spec}" for section in SECTIONS for name, spec in _walk(data.get(section, {}))
            if _bad(name, spec, release)]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def check_text(path: Path, release: bool = False) -> list[str]:
    """pnpm-workspace.yaml and lockfiles. A line naming @onepeek/ opens a block that ends at the next line indented the
    same or less. In it, only the block's own version/specifier/resolved lines count (not its nested dependencies)."""
    found, key_indent, child_indent = [], None, None
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        if key_indent is not None and _indent(line) <= key_indent:
            key_indent = child_indent = None
        if "@onepeek/" in line:
            key_indent, child_indent = _indent(line), None
            hit = _hit(line, release)
        elif key_indent is not None:
            if child_indent is None:
                child_indent = _indent(line)
            hit = _indent(line) == child_indent and OWN_FIELD.match(line.strip()) and _hit(line, release)
        else:
            hit = False
        if hit:
            found.append(f"{path}:{n}: {line.strip()}")
    return found


def main(argv: list[str], env=None) -> int:
    env = os.environ if env is None else env
    args = list(argv)
    mode = None
    if "--mode" in args:
        i = args.index("--mode")
        mode = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
    if mode is None:
        mode = "release" if env.get("GITHUB_BASE_REF") == "release" else "dev"
    if mode not in ("dev", "release"):
        print(f"::error::--mode must be dev or release, not '{mode}'.")
        return 2
    release = mode == "release"
    root = Path(args[0] if args else ".")
    found = scan(root, release)
    for line in found:
        if release:
            print(f"::error::{line} is a prerelease of an @onepeek package, refused on a pull request into release; release the producer first and pin its stable version on dev.")
        else:
            print(f"::error::{line} is a pull-request preview of an @onepeek package; merge the producing pull request first and depend on its real version.")
    if not release:
        warn_headed_for_release(scan(root, True), set(found), env)
    return 1 if found else 0


def scan(root: Path, release: bool) -> list[str]:
    found: list[str] = []
    for p in sorted(root.rglob("*")):
        if SKIP_DIRS.intersection(p.parts) or not p.is_file():
            continue
        if p.name == "package.json":
            found += check_package_json(p, release)
        elif p.name == "pnpm-workspace.yaml" or p.name in LOCKFILES:
            found += check_text(p, release)
    return found


def warn_headed_for_release(hits: list[str], errors: set[str], env) -> None:
    """Dev mode (T262): a `-next` pin is allowed on dev, but the release pull request refuses it. Say so on the dev
    pull request that brings it in (a warning, exit code unchanged), so the producer is released before the release
    pull request is opened instead of after it goes red (release 3, onepeek-web #209)."""
    ahead = [line for line in hits if line not in errors]
    for line in ahead:
        print(f"::warning::{line} is a prerelease of an @onepeek package: allowed on dev, refused on the release pull request; release the producer and pin its stable version before the release.")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if ahead and summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"**Headed for release:** {len(ahead)} prerelease @onepeek pin(s) the release pull request will refuse; release the producer first.\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
