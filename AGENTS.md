Agents: first run `vanguard install` (OnePeek/vanguard), then read its `cards/<your role>.md`. Nothing else in this repo says how agents work.

# AGENTS.md: .github

OnePeek's organisation-wide GitHub files: the shared CI workflows, their scripts and tests, the pull request template, the contributing and security guides, and the organisation profile. Every OnePeek repo uses these unless it has its own copy. This repo is public. It implements the CI parts of `onepeek-docs` `standards/branching-and-delivery.md` and `architecture/lld/infra/` (foundation-playbook, delivery-pipelines, ci-runners).

## Start here
- For any detail (what to build, how it behaves, names, data, limits), look in `onepeek-docs` first: begin with `standards/engineering-standards.md` and `standards/repo-map.md`, then grep and read only the files the task needs.
- Layout:
  - `.github/workflows/`: shared reusable workflows (`secret-scan`, `fast-checks`, `reuse-green`, `ready`, `release-tag`, and `release-lock`, the release lock of foundation-playbook §5.4 for releases outside `release-ecs`/`operate`; since §5.4a one key per scope (`locks/{infra,backend,web,mcp}.json`, plus `locks/release.json`, which only infra still takes, so backend, web and mcp releases run in parallel, T211), taken try-or-release, with a phase in each record that `finish` acts on, every wait capped by `scripts/check_lock_limits.py` against the runners' lifetimes) that every repo calls as `OnePeek/.github/.github/workflows/<name>.yml@<commit SHA>`. Every action is pinned to a commit SHA; downloaded tools are pinned and checksum-verified. Rules: `onepeek-docs/standards/branching-and-delivery.md`.
  - **Supply chain (foundation-playbook §12a slice 4).** `ci-image-bump.yml` (weekly, caller-scheduled: moves digest-pinned CI container `image:` lines to their tag's current digest, failing on a pinned line it cannot move; pushes and opens a pull request only with the optional `CI_BUMP_APP_ID`/`CI_BUMP_APP_PRIVATE_KEY` App secrets (the onepeek-ci-bump App, docs PR #183); logic in `scripts/bump_ci_images.py`); workflow-lint rule 6 in `scripts/check_runner_labels.py` refuses a job `services:`/`container:` image that is not `image: <name>@sha256:<digest> # <tag>` on its own line (an exact `${{ inputs.* }}` or `${{ matrix.* }}` image passes: the caller pins it).
  - **Runners (founder ruling 2026-11-15, F694: every job on our runners, never GitHub-hosted, prod included).** Every reusable workflow takes `runner` (default `onepeek`) and maps it, with the job's class, to `runs-on` itself: `canary` picks the canary class; `onepeek`, `github`, unset and any other value pick our class (fail closed to our runners); the stateful class is always `onepeek-arm64-od`. One extra value, `shard`, exists only in `ready.yml` (T356, decision 1489): it runs the summary on the test shards' class (`onepeek-arm64`); the lint accepts that one form (`SHARD_FORM`) and nowhere else. Private callers pass `runner: ${{ vars.RUNNER || 'github' }}` and never a label. The one exception is the reserved value `public-hosted` (`ubuntu-latest`), passed only by the public repos' own CI (this repo's `workflow-lint`, `tag-main`, `ci-image-bump-caller` and `spot-rerun-caller`), because our runners never take a public repo's job; the release workflows (`release-ecs`, `operate`, `release-lock`, `release-notify`) have no such branch. `scripts/check_runner_labels.py` enforces the rules (`onepeek-infra` `docs/lld/ci-runners.md` §5.3-5.4; rule 7 refuses any GitHub-hosted label elsewhere, rule 2 refuses `public-hosted` in a private repo). The prod-privileged list `github-only-jobs.yaml` is retired: what keeps prod credentials apart is the prod roles' trust, not the runner.
  - `PULL_REQUEST_TEMPLATE.md`: what changed, why, the docs link and how it was tested.
  - `CONTRIBUTING.md` and `SECURITY.md`: how to contribute and how to report a vulnerability.
  - `profile/`: the organisation's public profile page.
  - `pins.yml` (every repo calls it): the repo's `OnePeek/.github` pins are all one `v*` tag's commit (logic in `scripts/check_pins.py`; the docs-pin rule is gone, DOC-1). In a public repo (`github.event.repository.visibility == 'public'`; a schedule event has no repository and skips it) the `actions/pins` step also runs `scripts/check_runner_labels.py --kind public` on the caller's workflows, so a call of a shared workflow without `runner: public-hosted` fails there (FU-PUBLIC-RUNNER). `depends-on.yml` and `scripts/check_depends_on.py` are gone (PIPE-SIMPLE v2 DOC-3, v1.28.0): the merge tool (`vanguard ship`, vanguard `tools/depends_on.py`) reads a `Depends on:` line itself. `spot-rerun.yml` (R1 of `ci-runners.md` §4; a repo's `spot-rerun-caller.yml` runs it on `workflow_run: completed` with conclusion failure for its CI workflows): when a failed job's log shows a spot reclaim and the run is on attempt 1 or 2 (F558: at most 3 attempts), it re-runs the failed jobs once per attempt and writes the job names to the run summary (logic in `scripts/spot_rerun.py`). `ready.yml` (`ci / ready`): the one summary job every CI workflow ends in; it fails on any failed, cancelled, unknown or unlisted-skipped job and prints a table of job, result and how to reproduce locally. `fast-checks.yml` `docs: true` input: relative links, front matter, code fences (`actions/docs`). `package-cleanup.yml` (weekly, in each publishing repo): old `-next.*` and `0.0.0-pr<N>.*` npm versions go (§8a C3). Workflows that read other repos use the agents' App token (`AGENTS_APP_CLIENT_ID`/`AGENTS_APP_PRIVATE_KEY`, §8a S6); there is no fallback token (`ORG_READ_TOKEN` and `INFRA_READ_TOKEN` are retired).
  - **Release notices (W1-SLACK-GH, v1.29.0).** `release-ecs.yml` ends in a `notify` job and `release-notify.yml` (the last job of a release that does not run `release-ecs.yml`, the infra release) does the same: one Slack message to #deploys per release at its end, from one shared notifier, `scripts/notify_release.py`, read at the workflow's own commit; the optional secret `SLACK_DEPLOYS_WEBHOOK`; none for a dry run, a skipped run or prod (the rules are in `release-ecs.yml`'s header). The two `notify` jobs are the only fail-open jobs of the release workflows (our small class, at most 3 minutes, `continue-on-error` on the job and every step): `FAIL_OPEN` in `scripts/test_notify_release.py` lists them, `build-extra`'s lookup of a finished sandbox image (it falls back to the build) and its late `tree-<key>` tag are fail-open steps too (`FAIL_OPEN_STEPS`, T411), and a test refuses `continue-on-error` on any other job or step of `release-ecs.yml`, `release-notify.yml`, `release-lock.yml` or `operate.yml`; everything else fails closed.
  - **`finish-when: healthy` (T411, `release-ecs.yml`, off by default, refused for prod).** The `deploy` job posts "live, still watching" once every task of every rolled service is healthy, then keeps its machine and the release lock until ECS has finished its deploy-alarm bake (steps `live` and `bake`; `rollout_wait` with `LOCK_STABLE_UNTIL=healthy`, then again with `LOCK_STABLE_SEEN=all`). A late alarm or a dead machine is a failed `deploy` job, so `finish` puts every service back; the version tag and the final notice come only after the watch. The `live` step is fail-open (`FAIL_OPEN`).
  - **Reuse and the growth guard (T411).** `reuse-green.yml` answers `reused` (same tree, green) or `source_green` (green at the final head, another tree: the caller may run a short job on the merged tree, never named like a gate). `scripts/stage_budget.py` compares this run's job and step times with the caller's `.github/stage-budgets.yaml` (`<job or step>: <n>m` per line) in `ready.yml` (input `budgets`; the caller's job needs `actions: read`) and in `release-notify.yml` and `release-ecs.yml` (job `finish`, before the notice): a warning, a summary row and, for a release, a line in the notice; it always exits 0 and is not a gate. `scripts/tf_test_selection.py` has no workflow here: onepeek-infra's `checks.yml` runs it at its pin.
  - `scripts/check_caller_inputs.py` (delivery-pipelines §6.4a, F35): every job-level call of a `OnePeek/.github` reusable workflow (read at its pin in the `.github` checkout) or a local `./.github/workflows/<file>` passes each `required: true` input (a default does not excuse it) and secret (or `secrets: inherit`), and no undeclared input or secret; a pin, file or workflow it cannot read fails. `pins.yml` runs it on every pull request (`--shared _shared`, or `.` inside `.github`); `vanguard local-ci` runs it in `shared_checks()` with `--shared $ONEPEEK_WORKSPACE/.github`.
- Principles: **mirror the standards** (these files repeat `engineering-standards.md` in short form; when the standards change, these change with them). **Public by design** (nothing here may hold a secret, an internal link or personal data).

## Build kit
- Units: none (no Build-kit unit); builds work from `onepeek-docs` `architecture/lld/infra/foundation-playbook.md` §8a directly.
- Packet: none.
- Repo-specific skills and agents: none.
- Pending founder decisions: none.

## Gates (run all before reporting; CI runs the same, `workflow-lint.yml`)
- `actionlint` — workflow syntax and expressions.
- `zizmor --min-severity medium .github/workflows` — workflow security lint.
- `python scripts/check_runner_labels.py --kind public --repo OnePeek/.github .github/workflows` — runner label rules.
- `python -m unittest discover -s scripts -p 'test_*.py'` — every script test.
- `python scripts/check_service_list.py` and `python scripts/check_lock_limits.py` — the service list and the release-lock limits against `onepeek-infra` config.

## Branches and CI
- Trunk: `dev` (decision 176). Merge style: squash into `dev`; `tag-main.yml` (the name kept) cuts a `v*` tag on every merge.
- CI workflows: `workflow-lint.yml` (the gates above, plus `pins.yml`, `fast-checks.yml` called locally and `ready.yml` on itself).
- Deploys: none; callers pin a tag's commit.

## Status
The shared workflows are live; open work is in the orchestrator's task list.

## Repo traps
- Repos pin the shared workflows by full commit SHA with the tag as a trailing comment (`@<sha> # v1.4.0`), all pins one `v*` tag's commit (`scripts/check_pins.py`); never a moving tag, never a pin edited by hand (`python3 scripts/bump_pins.py <repo-dir> <tag> <sha>`).
- A tag is cut on every push to `dev`, so a merge with no workflow change still needs no pin round (pins need one `v*` tag, not the newest).
- Script copies inlined into workflows (for example `job_usage.py` in `ready.yml`) stay verbatim copies of `scripts/`; tests keep them identical.
- A new `required: true` input of a reusable workflow means updating every caller in the same change set (`scripts/check_caller_inputs.py`).

## Docs gaps
When the docs are silent or disagree, stop and fix the docs first (Vanguard `playbooks/build.md`, docs gaps).

## Never
- Put a secret, an internal link or personal data in this public repo.
- Name the prior internal product; canonical names come from founder decision 97.
- Commit, push, merge or deploy without an explicit instruction from a person.
