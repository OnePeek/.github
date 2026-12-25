#!/usr/bin/env python3
"""One Slack message per release, at its end, to #deploys (founder decision 2026-11-15; W1-SLACK-GH rulings 1-4).

The one shared notifier: release-ecs.yml's finish job (its notify steps) and release-notify.yml (the infra release's last job) run this
exact file, checked out from OnePeek/.github at the workflow's own commit. It posts one plain-text message:

    [<repo>] <version> -> <env>: <RESULT>
    commit <sha7> | <duration> | <readiness path>: <outcome>   (the readiness fact is left out when its step was skipped; RV-113)
    rolled out; after the bake ...: it posts to <channel> (SUCCESS of release-ecs.yml only, WATCH set; REL-FAST, RV-112)
    version tag v<version> not created: <reason>         (release-ecs.yml's tag step failed, was cancelled or left a note; RV-115)
    over budget: <stage> <took> (budget <time>); ...     (BUDGET_LINE set: the growth guard's stages, stage_budget.py; T411)
    the earlier "live, still watching" no longer holds: ...   (it was posted and the release did not hold; T411)
    failed step: <job> / <step>                          (FAILED and ROLLED BACK only, when the jobs API says)
    <run> | <PR #n> | <commit>                           (Slack links)

With PROGRESS=watching (release-ecs.yml's deploy job, finish-when: healthy; T411) RESULT is "live, still watching" and
one line says what is still watched; the message above still follows at the end. Else RESULT is ROLLED BACK (ROLLBACK=success), else CANCELLED (a needed job was cancelled), else ROLLED BACK (PUT_BACK=true:
the unlock put the services back, as after a dead deploy machine), else FAILED (a needed job failed,
or WATCH is set and is not success), else SUCCESS; the tag's result (TAG: the tag step's outcome in release-ecs.yml since T356 S7) never counts. Nothing is posted at the start of a release (the channel stays quiet).

It never fails or slows a release: an unset SLACK_WEBHOOK is one ::warning:: and no post (F680: visible); a Slack error or timeout
(curl --max-time 10, one retry) or any error of this script is one ::warning::; the exit status is always 0. The webhook
URL is never printed or put on a command line: curl reads it from its standard input (--config -), and any output of
curl is scrubbed of it before it is shown.

Environment: PROGRESS (optional), SLACK_WEBHOOK, ENVIRONMENT, VERSION, RESULTS (a JSON list of the needed jobs' results, the workflow's
`toJSON(needs.*.result)`; in release-ecs.yml's finish job, plus that job's status before its tag step), ROLLBACK, WATCH (optional), PUT_BACK, SAID_LIVE, DEPLOY and FINISH_WHEN
(optional: the unlock's put-back output, the deploy job's said-live output and result, the caller's input), STATUS and STATUS_PATH (optional), STARTED (epoch seconds,
optional), HEAD_MESSAGE (optional), ALERTS_CHANNEL (optional: the Slack channel the environment's deploy alarms post to,
the caller's input; unset, the line says "the alerts channel"), TAG and TAG_NOTE (optional: the tag step's outcome and
note), BUDGET_LINE (optional: stage_budget.py's output `line`), GH_TOKEN (optional, for the failed step and a missing start), and the runner's
GITHUB_SERVER_URL, GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GITHUB_SHA.
Standard library only.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

LIMIT = 2900  # Slack's text limit is 3,000 characters; the message stays under it
CURL = ["curl", "--silent", "--show-error", "--fail", "--max-time", "10", "--retry", "1",
        "--header", "Content-Type: application/json", "--config", "-"]
CURL_TIMEOUT = 30  # seconds: two tries of at most 10 each, plus the retry's wait; a hung curl is killed
API_TIMEOUT = 10
ROLLED_OUT = "rolled out; after the bake a deploy alarm only notifies (no automatic rollback): it posts to %s"
# T411: release-ecs.yml's deploy job with finish-when: healthy (PROGRESS=watching), before ECS's deploy-alarm bake.
LIVE = "live, still watching"
WATCHING = ("every service runs this release and is healthy; the deploy alarms are watched for some more minutes: an alarm "
            "puts every service back. A second message gives the end result, and the version tag comes only then")
# The steps of release-ecs.yml's deploy job that tell, from the jobs API, whether LIVE was posted when the job's machine died.
LIVE_STEP, SAID_STEP = "Live, still watching", "Slack has the live notice"
PR = re.compile(r"Merge pull request #(\d+)|\(#(\d+)\)\s*$")


def result_of(env: dict) -> str:
    try:
        results = json.loads(env.get("RESULTS") or "[]")
    except ValueError:
        results = ["unknown"]
    if not isinstance(results, list):
        results = ["unknown"]
    if env.get("TAG") and env["TAG"] in results:
        # REL-AUTOTAG, RV-115: the version tag is made after the release is done; its job never decides the result.
        results.remove(env["TAG"])
    if env.get("ROLLBACK") == "success":
        return "ROLLED BACK"
    if "cancelled" in results:
        return "CANCELLED"
    if env.get("PUT_BACK") == "true":
        return "ROLLED BACK"
    if any(r not in ("success", "skipped") for r in results):
        return "FAILED"
    if "WATCH" in env and env["WATCH"] != "success":
        return "FAILED"
    return "SUCCESS"


def escape(text: str) -> str:
    """Slack mrkdwn control characters (&, <, >) in text we did not write."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def minutes(seconds: int) -> str:
    return "%dm %02ds" % divmod(max(seconds, 0), 60)


def pr_number(message: str) -> str:
    first = (message or "").splitlines()[0] if message else ""
    m = PR.search(first)
    return (m.group(1) or m.group(2)) if m else ""


def api_jobs(env: dict) -> list:
    """This run attempt's jobs from the GitHub API, or [] on any error (best effort, never fails)."""
    token = env.get("GH_TOKEN")
    if not token:
        return []
    url = "%s/repos/%s/actions/runs/%s/attempts/%s/jobs?per_page=100" % (
        env.get("GITHUB_API_URL", "https://api.github.com"), env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"],
        env.get("GITHUB_RUN_ATTEMPT", "1"))
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                                   "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT) as answer:
            jobs = json.load(answer).get("jobs")
        return jobs if isinstance(jobs, list) else []
    except Exception:  # noqa: BLE001 - a notice is best effort
        return []


TAG_STEP = "Tag the released commit"


def failed_step(jobs: list) -> str:
    """The first failed job and step of this attempt, never the version tag (job or step).

    T356 S7: the notice is a step of release-ecs.yml's finish job, so that job is still in progress (no conclusion yet)
    when this runs: its failed steps count as well. The version tag runs after the release and never decides the
    notice (RV-115 r2), whether it is the old tag job or the finish job's tag step.
    """
    for job in jobs:
        if not isinstance(job, dict) or str(job.get("name", "")).split(" / ")[-1] == "tag":
            continue
        running = job.get("conclusion") is None and job.get("status") == "in_progress"
        if job.get("conclusion") != "failure" and not running:
            continue
        for step in job.get("steps") or []:
            if (isinstance(step, dict) and step.get("conclusion") == "failure"
                    and not str(step.get("name", "")).startswith(TAG_STEP)):
                return "%s / %s" % (job.get("name", "?"), step.get("name", "?"))
        if not running:
            return str(job.get("name", "?"))
    return ""


def said_live(env: dict, jobs: list) -> str:
    """Whether this release posted "live, still watching": "yes", "maybe" or "no"."""
    said = env.get("SAID_LIVE") or ""
    if said in ("true", "no"):
        return "yes" if said == "true" else "no"
    if env.get("FINISH_WHEN") != "healthy" or (not said and env.get("DEPLOY") not in ("failure", "cancelled")):
        return "no"
    if said:   # tried, and Slack gave no clear answer
        return "maybe"
    # The deploy machine died with its outputs: the steps it had reported say it, when the API has them.
    for job in jobs:
        for step in (job.get("steps") or []) if isinstance(job, dict) else []:
            name, conclusion = str(step.get("name", "")), step.get("conclusion")
            if name.startswith(SAID_STEP) and conclusion == "success":
                return "yes"
            if name.startswith(LIVE_STEP) and conclusion == "skipped":
                return "no"
    return "maybe"


def live_is_over(env: dict, jobs: list) -> str:
    """The line that takes an earlier "live" back after a release that did not hold, or ""."""
    put_back = env.get("ROLLBACK") == "success" or env.get("PUT_BACK") == "true"
    if not put_back and env.get("WATCH") == "success":
        return ""   # it failed after a clean watch: the services still run this release
    said = said_live(env, jobs)
    if said == "no":
        return ""
    return "%s no longer holds: %s" % (
        'the earlier "%s"' % LIVE if said == "yes" else 'if this release said "%s" earlier, that' % LIVE,
        "every service was put back on what it ran before this release" if put_back
        else "nothing confirms that the services were put back, check the run")


def first_start(jobs: list) -> int | None:
    starts = []
    for job in jobs:
        try:
            starts.append(datetime.datetime.fromisoformat(str(job["started_at"]).replace("Z", "+00:00")).timestamp())
        except (KeyError, TypeError, ValueError):
            continue
    return int(min(starts)) if starts else None


def build_message(env: dict, jobs: list | None = None, now: int | None = None) -> str:
    result = LIVE if env.get("PROGRESS") == "watching" else result_of(env)
    if jobs is None:
        need_api = result not in ("SUCCESS", LIVE) or not env.get("STARTED")
        jobs = api_jobs(env) if need_api else []
    now = int(time.time()) if now is None else now
    repo_full = env["GITHUB_REPOSITORY"]
    repo = repo_full.split("/")[-1]
    sha = env.get("GITHUB_SHA", "")
    server = env.get("GITHUB_SERVER_URL", "https://github.com")
    run = "%s/%s/actions/runs/%s" % (server, repo_full, env.get("GITHUB_RUN_ID", ""))
    if env.get("GITHUB_RUN_ATTEMPT", "1") not in ("", "1"):
        run += "/attempts/%s" % env["GITHUB_RUN_ATTEMPT"]
    version = env.get("VERSION") or sha[:7]
    lines = ["[%s] %s -> %s: %s" % (escape(repo), escape(version[:80]), escape(env.get("ENVIRONMENT", "?")[:40]), result)]

    facts = ["commit %s" % sha[:7]]
    started = env.get("STARTED", "")
    start = int(started) if started.isdigit() else first_start(jobs)
    if start is not None:
        facts.append("took %s" % minutes(now - start))
    if env.get("STATUS") and env["STATUS"] != "skipped":  # RV-113: a failed or cancelled run never reached the check
        facts.append("%s: %s" % (escape(env.get("STATUS_PATH") or "status")[:40], escape(env["STATUS"])[:20]))
    lines.append(" | ".join(facts))
    if result == LIVE:
        lines.append(WATCHING)
    if result == "SUCCESS" and "WATCH" in env:
        # REL-FAST (founder 2026-11-18): the release ends at stable + smoke; ECS's deploy-alarm bake (in the rollout) is the
        # only automatic rollback. The deploy alarms stay on after it and only notify: the slack-alerts function posts them
        # to the channel infra's config names (aws-stack §10.12; preprod: #alerts-critical, RV-112), the caller's input.
        channel = (env.get("ALERTS_CHANNEL") or "").strip()
        lines.append(ROLLED_OUT % (escape(channel[:80]) if channel else "the alerts channel"))

    taken_back = live_is_over(env, jobs) if result not in ("SUCCESS", LIVE) else ""
    if taken_back:
        lines.append(taken_back)

    tag, note = env.get("TAG", ""), (env.get("TAG_NOTE") or "").strip()
    if tag in ("failure", "cancelled") or note:
        tag_name = "v" + (env.get("VERSION") or "?")
        fallback = "the tag job was cancelled" if tag == "cancelled" else "see the run"  # RV-115 r2
        lines.append("version tag %s not created: %s" % (escape(tag_name[:80]), escape(note)[:300] if note else fallback))

    over = (env.get("BUDGET_LINE") or "").strip()
    if over:
        lines.append("over budget: %s" % escape(over[:300]))

    if result in ("FAILED", "ROLLED BACK"):
        step = failed_step(jobs)
        lines.append("failed step: %s" % (escape(step)[:300] if step else "see the run"))

    links = ["<%s|run>" % run]
    number = pr_number(env.get("HEAD_MESSAGE", ""))
    if number:
        links.append("<%s/%s/pull/%s|PR #%s>" % (server, repo_full, number, number))
    links.append("<%s/%s/commit/%s|commit>" % (server, repo_full, sha))
    lines.append(" | ".join(links))
    return "\n".join(lines)[:LIMIT]


def post(webhook: str, text: str) -> tuple[bool, str]:
    """Posts the message; (ok, what to show). The webhook goes to curl on standard input, never on its command line."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as body:
        json.dump({"text": text}, body)
    config = 'url = "%s"\ndata-binary = "@%s"\n' % (webhook.replace("\\", "\\\\").replace('"', '\\"'), body.name)
    try:
        done = subprocess.run(CURL + ["--output", os.devnull], input=config, capture_output=True, text=True,
                              timeout=CURL_TIMEOUT)
        said = (done.stdout + done.stderr).replace(webhook, "***").strip()
        return done.returncode == 0, "curl exit %d%s" % (done.returncode, (": " + said[:300]) if said else "")
    except subprocess.TimeoutExpired:
        return False, "curl timed out after %d s" % CURL_TIMEOUT
    except OSError as e:
        return False, "curl could not run (%s)" % e.__class__.__name__
    finally:
        os.unlink(body.name)


def note_said(env: dict, said: str) -> None:
    """The live step's output `said`: true (posted), unknown (tried, no clear answer) or no."""
    if env.get("PROGRESS") == "watching" and env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write("said=%s\n" % said)


def main(env: dict | None = None) -> int:
    env = dict(os.environ) if env is None else env
    webhook = env.get("SLACK_WEBHOOK", "").strip()
    try:
        if not webhook:
            print("::warning::SLACK_DEPLOYS_WEBHOOK is not set: no release notice is posted to Slack (F680: set the secret, or pass it from the caller).")
            note_said(env, "no")
            return 0
        text = build_message(env)
        ok, said = post(webhook, text)
        note_said(env, "true" if ok else "unknown")
        if ok:
            print("Posted the release notice to Slack:\n" + text)
        else:
            print("::warning::The release notice was not posted to Slack (%s); the release is not affected." % said)
    except Exception as e:  # noqa: BLE001 - a notice never fails a release
        print("::warning::The release notice failed (%s); the release is not affected." % e.__class__.__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
