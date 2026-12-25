"""Tests for scripts/notify_release.py and the notify jobs of release-ecs.yml and release-notify.yml (W1-SLACK-GH)."""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import notify_release as nr  # noqa: E402

SCRIPT = Path(__file__).parent / "notify_release.py"
WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
HOOK = "https://hooks.slack.example/services/T000/B000/s3cr3tW3bh00k"
# The fail-open policy: the only jobs of the release workflows that may carry continue-on-error (job or step) or swallow
# an error. Everything else in a release fails closed.
FAIL_OPEN = {("release-ecs.yml", "finish"), ("release-ecs.yml", "build-extra"), ("release-ecs.yml", "deploy"),
             ("release-notify.yml", "notify")}
# T356 S7: release-ecs.yml's notice is five steps at the end of its finish job (one job hop saved), so there only those
# steps, and the results step that feeds them, may carry continue-on-error; the job itself fails closed.
# T411: build-extra's lookup of a finished sandbox image (and the code it needs) falls back to the build, and its late
# tag tree-<key> only helps the next release; its scan, signature, promote and record steps fail closed.
FAIL_OPEN_STEPS = {("release-ecs.yml", "finish"): {"results", "notify-sha", "notify-shared", "budget-file", "budget", None},  # None: the post step
                   ("release-ecs.yml", "deploy"): {"recheck", "live"},  # T411: the notice "live, still watching" and the check before it
                   ("release-ecs.yml", "build-extra"): {"gh-code", "lookup", "tree-tag"}}


def ecs_notify_steps() -> list:
    """release-ecs.yml's notice: the last five steps of its finish job (the growth guard's two before the post, T411)."""
    return load("release-ecs.yml")["jobs"]["finish"]["steps"][-5:]
RELEASE_WORKFLOWS = ("release-ecs.yml", "release-notify.yml", "release-lock.yml", "operate.yml")
NOW = 1_800_000_000

# A stand-in curl: records its argv and standard input, then behaves as CURL_MODE says.
FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, re, sys, time
config = sys.stdin.read()
log = os.environ["CURL_LOG"]
body = ""
m = re.search(r'data-binary = "@(.*)"', config)
if m and os.path.exists(m.group(1)):
    body = open(m.group(1)).read()
json.dump({"argv": sys.argv, "config": config, "body": body}, open(log, "w"))
mode = os.environ.get("CURL_MODE", "ok")
url = re.search(r'url = "(.*)"', config).group(1)
if mode == "fail":
    sys.stderr.write("curl: (22) The requested URL returned error: 404 for " + url + "\n")
    sys.exit(22)
if mode == "hang":
    time.sleep(30)
sys.exit(0)
'''


def base_env(**extra) -> dict:
    env = {"GITHUB_REPOSITORY": "OnePeek/backend-service", "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_SHA": "abcdef1234567890abcdef1234567890abcdef12", "GITHUB_SERVER_URL": "https://github.com",
           "ENVIRONMENT": "preprod", "VERSION": "0.7.0", "RESULTS": '["success","skipped","success"]',
           "ROLLBACK": "skipped", "WATCH": "success", "STATUS": "success", "STATUS_PATH": "/api/status",
           "STARTED": str(NOW - 723), "HEAD_MESSAGE": "Merge pull request #142 from OnePeek/release-pr\n\nbody",
           "ALERTS_CHANNEL": "#alerts-critical"}
    env.update(extra)
    return env


FAILED_JOBS = [
    {"name": "release / prepare", "conclusion": "success", "started_at": "2027-01-15T08:00:00Z", "steps": []},
    {"name": "release / verify", "conclusion": "failure", "started_at": "2027-01-15T08:05:00Z",
     "steps": [{"name": "Set up job", "conclusion": "success"},
               {"name": "10 minutes after stable, poll the rolled services' deploy alarms every 30 s",
                "conclusion": "failure"}]},
]


class Message(unittest.TestCase):
    def test_live_still_watching(self):
        # T411: the deploy job's notice names no end result: no RESULTS, WATCH or tag yet.
        env = {k: v for k, v in base_env(PROGRESS="watching").items() if k not in ("RESULTS", "ROLLBACK", "WATCH", "STATUS", "STATUS_PATH")}
        text = nr.build_message(env, jobs=[], now=NOW)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[backend-service] 0.7.0 -> preprod: live, still watching")
        self.assertEqual(lines[1], "commit abcdef1 | took 12m 03s")
        self.assertIn("an alarm puts every service back", lines[2])
        self.assertIn("the version tag comes only then", lines[2])
        self.assertEqual(len(lines), 4)
        for word in ("SUCCESS", "FAILED", "rolled out;"):
            self.assertNotIn(word, text)
        self.assertIn("SUCCESS", nr.build_message(base_env(PROGRESS=""), jobs=[], now=NOW))

    def over(self, jobs=(), **extra):
        return nr.build_message(base_env(**extra), jobs=list(jobs), now=NOW).splitlines()

    EARLIER = 'the earlier "live, still watching" no longer holds: '
    MAYBE = 'if this release said "live, still watching" earlier, that no longer holds: '
    BACK = "every service was put back on what it ran before this release"
    NOT_BACK = "nothing confirms that the services were put back, check the run"
    LATE = {"RESULTS": '["success","failure","failure"]', "WATCH": "skipped", "STATUS": "skipped", "DEPLOY": "failure", "FINISH_WHEN": "healthy"}

    def test_a_late_alarm_takes_the_earlier_live_back(self):
        jobs = [{"name": "release / deploy", "conclusion": "failure", "steps": [{"name": "Watch until ECS", "conclusion": "failure"}]}]
        lines = self.over(jobs, **self.LATE, SAID_LIVE="true", ROLLBACK="success", PUT_BACK="")
        self.assertEqual(lines[0], "[backend-service] 0.7.0 -> preprod: ROLLED BACK")
        self.assertEqual(lines[2:4], [self.EARLIER + self.BACK, "failed step: release / deploy / Watch until ECS"])
        lines = self.over(jobs, **self.LATE, SAID_LIVE="true", ROLLBACK="failure", PUT_BACK="")
        self.assertTrue(lines[0].endswith(": FAILED"))
        self.assertEqual(lines[2], self.EARLIER + self.NOT_BACK)
        lines = self.over(jobs, **self.LATE, SAID_LIVE="no", ROLLBACK="success", PUT_BACK="")   # it never went out
        self.assertNotIn("no longer holds", "\n".join(lines))

    def test_a_dead_deploy_machine_is_rolled_back_and_takes_the_earlier_live_back(self):
        # Its outputs are lost: the put-back is the unlock's, and the steps it had reported say whether live went out.
        dead = {**self.LATE, "SAID_LIVE": "", "ROLLBACK": "skipped"}
        said = [{"name": nr.LIVE_STEP + ". One notice", "conclusion": "success"}, {"name": nr.SAID_STEP, "conclusion": "success"},
                {"name": "Watch until ECS", "conclusion": None}]
        job = {"name": "release / deploy", "conclusion": "failure", "steps": said}
        lines = self.over([job], **dead, PUT_BACK="true")
        self.assertEqual(lines[0], "[backend-service] 0.7.0 -> preprod: ROLLED BACK")
        self.assertEqual(lines[2:4], [self.EARLIER + self.BACK, "failed step: release / deploy"])
        lines = self.over([job], **dead, PUT_BACK="")
        self.assertTrue(lines[0].endswith(": FAILED"))
        self.assertEqual(lines[2], self.EARLIER + self.NOT_BACK)
        self.assertEqual(self.over([], **dead, PUT_BACK="true")[2], self.MAYBE + self.BACK)   # no answer from the API
        skipped = {**job, "steps": [{"name": nr.LIVE_STEP + ". One notice", "conclusion": "skipped"}]}
        self.assertNotIn("no longer holds", "\n".join(self.over([skipped], **dead, PUT_BACK="true")))
        stable = {**dead, "FINISH_WHEN": "stable"}
        lines = self.over([], **stable, PUT_BACK="true")
        self.assertTrue(lines[0].endswith(": ROLLED BACK"))
        self.assertNotIn("no longer holds", "\n".join(lines))

    def test_live_is_taken_back_only_when_it_went_out_and_did_not_hold(self):
        text = lambda **e: "\n".join(self.over(**{"FINISH_WHEN": "healthy", "DEPLOY": "success", **e}))
        self.assertNotIn("no longer holds", text(SAID_LIVE="true"))   # SUCCESS
        self.assertNotIn("no longer holds", text(SAID_LIVE="true", RESULTS='["success","failure"]'))   # failed after a clean watch: still live
        self.assertNotIn("no longer holds", text(SAID_LIVE="", DEPLOY="skipped", WATCH="skipped", RESULTS='["failure","skipped"]'))
        smoke = {"WATCH": "skipped", "ROLLBACK": "success", "RESULTS": '["success","failure"]'}
        self.assertIn(self.EARLIER + self.BACK, text(SAID_LIVE="true", **smoke))
        self.assertIn(self.MAYBE + self.BACK, text(SAID_LIVE="unknown", **smoke))   # Slack gave no clear answer
        cancelled = text(SAID_LIVE="true", WATCH="skipped", RESULTS='["success","cancelled"]', PUT_BACK="true")
        self.assertIn(": CANCELLED\n", cancelled)
        self.assertIn(self.EARLIER + self.BACK, cancelled)

    def test_success(self):
        text = nr.build_message(base_env(), jobs=[], now=NOW)
        self.assertEqual(text.splitlines(), [
            "[backend-service] 0.7.0 -> preprod: SUCCESS",
            "commit abcdef1 | took 12m 03s | /api/status: success",
            "rolled out; after the bake a deploy alarm only notifies (no automatic rollback): it posts to #alerts-critical",
            "<https://github.com/OnePeek/backend-service/actions/runs/42|run> | "
            "<https://github.com/OnePeek/backend-service/pull/142|PR #142> | "
            "<https://github.com/OnePeek/backend-service/commit/abcdef1234567890abcdef1234567890abcdef12|commit>"])

    def test_the_alerts_channel_comes_from_the_caller_never_a_fixed_one(self):
        # RV-112 S1/S2: preprod's deploy alarms post to #alerts-critical (onepeek-infra config/preprod.yaml
        # slack_critical_alarms), not #alerts; the channel is the caller's input, and the line says an alarm after the
        # bake only notifies.
        line = lambda **e: nr.build_message(base_env(**e), jobs=[], now=NOW).splitlines()[2]
        self.assertEqual(line(ALERTS_CHANNEL="#alerts"), "rolled out; after the bake a deploy alarm only notifies "
                                                         "(no automatic rollback): it posts to #alerts")
        for unset in ("", "   "):
            self.assertEqual(line(ALERTS_CHANNEL=unset), "rolled out; after the bake a deploy alarm only notifies "
                                                         "(no automatic rollback): it posts to the alerts channel")
        env = base_env()
        del env["ALERTS_CHANNEL"]
        self.assertIn("it posts to the alerts channel", nr.build_message(env, jobs=[], now=NOW))
        self.assertIn("posts to &lt;!channel&gt;", line(ALERTS_CHANNEL="<!channel>"))  # escaped, never a Slack mention
        self.assertLessEqual(len(line(ALERTS_CHANNEL="#" + "a" * 500)), 200)

    def test_release_ecs_passes_its_alerts_channel_input_to_the_notifier(self):
        doc = load("release-ecs.yml")
        self.assertEqual(doc["jobs"]["finish"]["steps"][-1]["env"]["ALERTS_CHANNEL"], "${{ inputs.alerts-channel }}")
        given = call_of(doc)["inputs"]["alerts-channel"]
        self.assertIs(given.get("required", False), False)
        self.assertEqual(given.get("default", ""), "")  # no channel is fixed here: the caller names it per environment

    def test_only_a_success_with_a_watch_says_rolled_out_watching(self):
        # REL-FAST: release-ecs.yml (WATCH set) says it keeps watching; the infra release (no WATCH) and failures do not.
        env = base_env()
        del env["WATCH"]
        self.assertNotIn("rolled out", nr.build_message(env, jobs=[], now=NOW))
        failed = nr.build_message(base_env(RESULTS='["success","failure"]'), jobs=[], now=NOW)
        self.assertNotIn("rolled out", failed)

    def test_failed_names_the_failed_job_and_step(self):
        text = nr.build_message(base_env(RESULTS='["success","failure"]', WATCH="failure"), jobs=FAILED_JOBS, now=NOW)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[backend-service] 0.7.0 -> preprod: FAILED")
        self.assertEqual(lines[2], "failed step: release / verify / 10 minutes after stable, poll the rolled services' "
                                   "deploy alarms every 30 s")

    def test_rolled_back(self):
        text = nr.build_message(base_env(RESULTS='["success","failure"]', ROLLBACK="success", WATCH="failure"),
                                jobs=FAILED_JOBS, now=NOW)
        self.assertTrue(text.startswith("[backend-service] 0.7.0 -> preprod: ROLLED BACK\n"), text)
        self.assertIn("failed step: release / verify / ", text)

    def test_cancelled(self):
        text = nr.build_message(base_env(RESULTS='["success","cancelled","skipped"]'), jobs=[], now=NOW)
        self.assertTrue(text.startswith("[backend-service] 0.7.0 -> preprod: CANCELLED\n"), text)
        self.assertNotIn("failed step", text)

    def test_a_watch_that_did_not_succeed_is_failed_even_with_no_failed_job(self):
        self.assertEqual(nr.result_of(base_env(WATCH="")), "FAILED")
        self.assertEqual(nr.result_of(base_env(WATCH="skipped")), "FAILED")

    def test_no_watch_key_and_all_green_is_success(self):
        env = base_env()
        del env["WATCH"]
        self.assertEqual(nr.result_of(env), "SUCCESS")

    def test_unreadable_results_are_failed(self):
        self.assertEqual(nr.result_of(base_env(RESULTS="not json")), "FAILED")
        self.assertEqual(nr.result_of(base_env(RESULTS='{"a": 1}')), "FAILED")

    def test_failed_with_no_step_known_points_at_the_run(self):
        text = nr.build_message(base_env(RESULTS='["failure"]'), jobs=[], now=NOW)
        self.assertIn("failed step: see the run", text)

    def test_infra_shape_without_version_status_or_start(self):
        env = base_env(GITHUB_REPOSITORY="OnePeek/onepeek-infra", VERSION="", STATUS="", STARTED="",
                       HEAD_MESSAGE="release: preprod (#301)")
        del env["WATCH"]
        text = nr.build_message(env, jobs=FAILED_JOBS[:1], now=NOW)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[onepeek-infra] abcdef1 -> preprod: SUCCESS")
        self.assertTrue(lines[1].startswith("commit abcdef1 | took "), lines[1])
        self.assertNotIn("status", lines[1])
        self.assertIn("/pull/301|PR #301>", lines[2])

    def test_no_pr_in_the_message_links_run_and_commit_only(self):
        text = nr.build_message(base_env(HEAD_MESSAGE="chore: direct push"), jobs=[], now=NOW)
        self.assertNotIn("PR #", text)
        self.assertIn("|commit>", text)

    def test_a_rerun_links_its_attempt(self):
        text = nr.build_message(base_env(GITHUB_RUN_ATTEMPT="2"), jobs=[], now=NOW)
        self.assertIn("/actions/runs/42/attempts/2|run>", text)

    def test_stays_under_3000_characters_and_escapes_slack_controls(self):
        jobs = [{"name": "j<b>&", "conclusion": "failure", "steps": [{"name": "s" * 5000, "conclusion": "failure"}]}]
        text = nr.build_message(base_env(RESULTS='["failure"]', VERSION="v" * 5000), jobs=jobs, now=NOW)
        self.assertLess(len(text), 3000)
        self.assertIn("j&lt;b&gt;&amp;", text)
        # The overall cap holds whatever field grows (here the repository name, which no field cap covers).
        long_repo = nr.build_message(base_env(GITHUB_REPOSITORY="OnePeek/" + "r" * 5000), jobs=[], now=NOW)
        self.assertLess(len(long_repo), 3000)


class JobsApi(unittest.TestCase):
    def serve(self, payload: bytes, status: int = 200):
        class Handler(http.server.BaseHTTPRequestHandler):
            seen = []

            def do_GET(self):  # noqa: N802
                Handler.seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_port, Handler.seen

    def test_reads_this_attempts_jobs(self):
        url, seen = self.serve(json.dumps({"jobs": FAILED_JOBS}).encode())
        jobs = nr.api_jobs(base_env(GITHUB_API_URL=url, GH_TOKEN="t", GITHUB_RUN_ATTEMPT="3"))
        self.assertEqual(nr.failed_step(jobs), "release / verify / 10 minutes after stable, poll the rolled services' "
                                               "deploy alarms every 30 s")
        self.assertEqual(seen, [("/repos/OnePeek/backend-service/actions/runs/42/attempts/3/jobs?per_page=100", "Bearer t")])

    def test_an_api_error_or_no_token_gives_nothing(self):
        url, _ = self.serve(b"oops", status=500)
        self.assertEqual(nr.api_jobs(base_env(GITHUB_API_URL=url, GH_TOKEN="t")), [])
        self.assertEqual(nr.api_jobs(base_env(GITHUB_API_URL="http://127.0.0.1:9", GH_TOKEN="t")), [])
        self.assertEqual(nr.api_jobs(base_env(GITHUB_API_URL=url)), [])

    def test_the_first_job_start_is_the_start_when_none_is_given(self):
        self.assertEqual(nr.first_start(FAILED_JOBS), 1800000000)  # 2027-01-15T08:00:00Z, the earlier of the two


class Main(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text("#!%s\n%s" % (sys.executable, FAKE_CURL.split("\n", 1)[1]))
        curl.chmod(0o755)
        self.log = self.tmp / "curl.json"
        self.path = "%s%s%s" % (bin_dir, os.pathsep, os.environ.get("PATH", ""))

    def run_main(self, mode: str = "ok", hook: str = HOOK, **extra):
        env = {**base_env(**extra), "PATH": self.path, "CURL_LOG": str(self.log), "CURL_MODE": mode,
               "SLACK_WEBHOOK": hook, "GITHUB_API_URL": "http://127.0.0.1:9"}
        return subprocess.run([sys.executable, "-B", "-I", str(SCRIPT)], env=env, capture_output=True, text=True,
                              timeout=60)

    def test_posts_one_message_with_the_url_only_on_standard_input(self):
        out = self.run_main()
        self.assertEqual(out.returncode, 0, out.stderr)
        call = json.loads(self.log.read_text())
        self.assertNotIn(HOOK, " ".join(call["argv"]))
        self.assertIn('url = "%s"' % HOOK, call["config"])
        for flag in ("--max-time", "--retry", "--fail", "--config"):
            self.assertIn(flag, call["argv"])
        self.assertEqual(call["argv"][call["argv"].index("--max-time") + 1], "10")
        self.assertEqual(call["argv"][call["argv"].index("--retry") + 1], "1")
        self.assertEqual(json.loads(call["body"])["text"].splitlines()[0], "[backend-service] 0.7.0 -> preprod: SUCCESS")
        self.assertNotIn(HOOK, out.stdout + out.stderr)

    def test_an_unset_secret_is_one_warning_and_no_post(self):
        # F680: a missing secret must be visible: a warning shows on the run's summary page, a notice is easy to miss.
        for hook in ("", "   "):
            out = self.run_main(hook=hook)
            self.assertEqual(out.returncode, 0)
            self.assertEqual(out.stdout.count("::warning::"), 1, out.stdout)
            self.assertNotIn("::notice::", out.stdout)
            self.assertIn("SLACK_DEPLOYS_WEBHOOK is not set", out.stdout)
            self.assertFalse(self.log.exists())

    def test_the_live_notice_reports_whether_it_was_posted(self):
        for n, (mode, hook, progress, want) in enumerate((("ok", HOOK, "watching", "said=true\n"), ("fail", HOOK, "watching", "said=unknown\n"),
                                                          ("ok", "", "watching", "said=no\n"), ("ok", HOOK, "", ""))):
            out = self.tmp / ("output%d" % n)
            self.run_main(mode=mode, hook=hook, PROGRESS=progress, GITHUB_OUTPUT=str(out))
            self.assertEqual(out.read_text() if out.exists() else "", want)

    def test_a_failing_curl_is_a_warning_exit_0_and_never_shows_the_url(self):
        out = self.run_main(mode="fail")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("::warning::The release notice was not posted to Slack (curl exit 22", out.stdout)
        self.assertNotIn(HOOK, out.stdout + out.stderr)
        self.assertNotIn("s3cr3tW3bh00k", out.stdout + out.stderr)

    def test_a_hung_curl_is_killed_and_is_a_warning(self):
        old = nr.CURL_TIMEOUT
        nr.CURL_TIMEOUT = 1
        self.addCleanup(setattr, nr, "CURL_TIMEOUT", old)
        os.environ["CURL_LOG"], os.environ["CURL_MODE"] = str(self.log), "hang"
        saved_path = os.environ.get("PATH", "")
        os.environ["PATH"] = self.path
        try:
            ok, said = nr.post(HOOK, "x")
        finally:
            os.environ["PATH"] = saved_path
            del os.environ["CURL_LOG"], os.environ["CURL_MODE"]
        self.assertEqual((ok, said), (False, "curl timed out after 1 s"))

    def test_no_curl_at_all_is_a_warning(self):
        env = {**base_env(), "PATH": str(self.tmp / "empty"), "SLACK_WEBHOOK": HOOK}
        out = subprocess.run([sys.executable, "-B", "-I", str(SCRIPT)], env=env, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("::warning::", out.stdout)
        self.assertNotIn(HOOK, out.stdout + out.stderr)

    def test_any_error_in_the_script_is_a_warning_and_exit_0(self):
        env = {k: v for k, v in base_env().items() if k != "GITHUB_REPOSITORY"}
        env.update({"PATH": self.path, "CURL_LOG": str(self.log), "SLACK_WEBHOOK": HOOK})
        out = subprocess.run([sys.executable, "-B", "-I", str(SCRIPT)], env=env, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("::warning::The release notice failed (KeyError)", out.stdout)
        self.assertNotIn(HOOK, out.stdout + out.stderr)


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def call_of(doc: dict) -> dict:
    return doc.get("on", doc.get(True))["workflow_call"]


class TagJob(unittest.TestCase):
    """RV-115: release-ecs.yml's tag job runs after the release is done; it never turns a release into FAILED."""

    def test_a_tag_only_failure_stays_success_with_one_tag_line(self):
        env = base_env(RESULTS='["success","success","failure"]', TAG="failure", TAG_NOTE="the GitHub API refused to create v0.7.0")
        text = nr.build_message(env, jobs=[], now=NOW)
        self.assertTrue(text.startswith("[backend-service] 0.7.0 -> preprod: SUCCESS"), text)
        self.assertIn("rolled out; after the bake", text)
        self.assertIn("version tag v0.7.0 not created: the GitHub API refused to create v0.7.0", text)
        self.assertNotIn("failed step", text)

    def test_a_tag_failure_without_a_note_points_to_the_run(self):
        text = nr.build_message(base_env(RESULTS='["success","failure"]', TAG="failure"), jobs=[], now=NOW)
        self.assertIn(": SUCCESS", text)
        self.assertIn("version tag v0.7.0 not created: see the run", text)

    def test_a_version_already_used_is_a_note_on_a_success(self):
        env = base_env(RESULTS='["success","success"]', TAG="success", TAG_NOTE="v0.7.0 was already used by bbbbbbbbbbbb")
        text = nr.build_message(env, jobs=[], now=NOW)
        self.assertIn(": SUCCESS", text)
        self.assertIn("version tag v0.7.0 not created: v0.7.0 was already used by bbbbbbbbbbbb", text)

    def test_another_failed_job_still_fails_the_release(self):
        env = base_env(RESULTS='["failure","failure"]', TAG="failure")
        self.assertEqual(nr.result_of(env), "FAILED")
        self.assertEqual(nr.result_of(base_env(RESULTS='["failure","success"]', TAG="success")), "FAILED")

    def test_a_cancelled_tag_job_gets_a_tag_line(self):
        text = nr.build_message(base_env(RESULTS='["success","cancelled"]', TAG="cancelled"), jobs=[], now=NOW)
        self.assertIn(": SUCCESS", text)
        self.assertIn("version tag v0.7.0 not created: the tag job was cancelled", text)

    def test_the_failed_step_never_names_the_tag_job(self):
        jobs = [{"name": "release / tag", "conclusion": "failure", "steps": [{"name": "Tag", "conclusion": "failure"}]},
                {"name": "release / finish", "conclusion": "failure", "steps": [{"name": "Smoke", "conclusion": "failure"}]}]
        self.assertEqual(nr.failed_step(jobs), "release / finish / Smoke")
        self.assertEqual(nr.failed_step(jobs[:1]), "")

    def test_a_skipped_status_is_not_shown(self):
        text = nr.build_message(base_env(RESULTS='["failure","skipped"]', STATUS="skipped"), jobs=[], now=NOW)
        self.assertNotIn("/api/status", text)

    def test_a_clean_tag_adds_no_line(self):
        text = nr.build_message(base_env(RESULTS='["success","success"]', TAG="success"), jobs=[], now=NOW)
        self.assertNotIn("version tag", text)


class OverBudget(unittest.TestCase):
    """T411: the growth guard's line in the notice; it never changes the result."""

    ENV = {"GITHUB_REPOSITORY": "OnePeek/onepeek-infra", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "7", "ENVIRONMENT": "preprod",
           "RESULTS": '["success"]', "STARTED": str(NOW - 60)}

    def test_one_line_when_set_and_none_when_not(self):
        text = nr.build_message({**self.ENV, "BUDGET_LINE": "apply <x> 20m 00s (budget 10m 00s)"}, [], NOW)
        self.assertIn("\nover budget: apply &lt;x&gt; 20m 00s (budget 10m 00s)\n", text)
        self.assertIn(": SUCCESS\n", text)
        for env in (self.ENV, {**self.ENV, "BUDGET_LINE": ""}):
            self.assertNotIn("over budget", nr.build_message(env, [], NOW))


class Workflows(unittest.TestCase):
    def test_both_notices_run_the_same_steps_but_their_env_ids_and_ifs(self):
        own = load("release-notify.yml")["jobs"]["notify"]["steps"]
        ecs = ecs_notify_steps()
        strip = lambda steps: [{k: v for k, v in st.items() if k not in ("env", "id", "if") or (k == "env" and i < len(steps) - 1)}
                               for i, st in enumerate(steps)]
        self.assertEqual(strip(ecs), strip(own))
        self.assertEqual([st.get("id") for st in ecs], ["notify-sha", "notify-shared", "budget-file", "budget", None])
        for steps in (ecs, own):
            self.assertEqual(steps[3]["env"], {"BUDGETS": "_caller/.github/stage-budgets.yaml", "GH_TOKEN": "${{ github.token }}"})
            self.assertEqual(steps[-1]["env"]["BUDGET_LINE"], "${{ steps.budget.outputs.line }}")
            self.assertEqual(steps[-1]["run"], "python3 -I _gh/scripts/notify_release.py")
            self.assertEqual(steps[-1]["env"]["SLACK_WEBHOOK"], "${{ secrets.SLACK_DEPLOYS_WEBHOOK }}")
            self.assertEqual(steps[1]["with"]["ref"], "${{ job.workflow_sha }}")
            self.assertEqual(steps[1]["with"]["sparse-checkout"].split(), ["scripts/notify_release.py", "scripts/stage_budget.py"])

    def test_the_notices_are_fail_open_short_and_on_our_runners(self):
        # F680: on both releases of 2026-11-15 the notify job, pinned to ubuntu-latest, was never started ("recent account
        # payments have failed or your spending limit needs to be increased"): a job that never starts is red whatever
        # continue-on-error says. release-notify.yml's job runs where every other job of the release runs: our small
        # class (F694: prod, an unset runner and `github` too), canary on canary. release-ecs.yml's notice runs in its
        # finish job (our on-demand class) since T356 S7.
        job = load("release-notify.yml")["jobs"]["notify"]
        self.assertIs(job["continue-on-error"], True)
        self.assertLessEqual(job["timeout-minutes"], 3)
        self.assertEqual(job["runs-on"], "${{ inputs.runner == 'canary' && 'onepeek-arm64-canary' || 'onepeek-arm64-small' }}")
        self.assertEqual(job["permissions"], {"contents": "read", "actions": "read"})
        finish = load("release-ecs.yml")["jobs"]["finish"]
        self.assertEqual(finish["runs-on"], "onepeek-arm64-od")
        self.assertEqual(finish["permissions"]["actions"], "read")
        for name, steps in (("release-notify.yml", job["steps"]), ("release-ecs.yml", ecs_notify_steps())):
            for st in steps:
                self.assertIs(st.get("continue-on-error"), True, (name, st.get("name")))
                self.assertLessEqual(st.get("timeout-minutes", 1), 1, (name, st.get("name")))
                self.assertNotIn("set -x", str(st.get("run", "")), name)
                self.assertNotIn("SLACK", str(st.get("run", "")), name)  # the URL only ever reaches the script's env

    def test_the_secret_is_optional_in_both(self):
        for name in ("release-ecs.yml", "release-notify.yml"):
            self.assertIs(call_of(load(name))["secrets"]["SLACK_DEPLOYS_WEBHOOK"]["required"], False, name)

    def test_release_ecs_notice_is_last_always_and_quiet_for_dry_runs_and_skips(self):
        doc = load("release-ecs.yml")
        finish = doc["jobs"]["finish"]
        self.assertEqual(set(finish["needs"]), set(doc["jobs"]) - {"finish"})   # finish is the last job
        self.assertIn("inputs.environment != 'prod'", finish["if"])
        first, shared, budget_file, budget, post = ecs_notify_steps()
        self.assertEqual(first["if"], "${{ always() && !inputs.dry-run && needs.prepare.outputs.skip != 'true' }}")
        self.assertEqual(shared["if"], "${{ always() && steps.notify-sha.outputs.ok == 'true' }}")
        # T411: the notice waits for the guard but never on its result, and the release result is taken before both.
        self.assertEqual(budget_file["if"], "${{ always() && steps.notify-shared.outcome == 'success' }}")
        self.assertEqual(budget["if"], "${{ always() && steps.budget-file.outcome == 'success' }}")
        self.assertEqual(post["if"], "${{ always() && steps.notify-shared.outcome == 'success' }}")
        env = post["env"]
        # RESULTS: the needed jobs' results plus this job's status before the tag step (the tag never decides it).
        self.assertEqual(env["RESULTS"], "${{ steps.results.outputs.results }}")
        steps = finish["steps"]
        ids = [st.get("id") for st in steps]
        results = steps[ids.index("results")]
        self.assertLess(ids.index("results"), ids.index("tag"))
        self.assertEqual(results["if"], first["if"])
        self.assertEqual(results["env"], {"NEEDS": "${{ toJSON(needs.*.result) }}", "JOB_STATUS": "${{ job.status }}"})
        self.assertEqual(env["ROLLBACK"], "${{ steps.rollback.outcome }}")
        self.assertEqual(env["WATCH"], "${{ steps.watch.outcome }}")
        self.assertEqual(env["PUT_BACK"], "${{ steps.unlock.outputs.put-back }}")
        self.assertEqual(env["SAID_LIVE"], "${{ needs.deploy.outputs.said-live }}")
        self.assertEqual(env["DEPLOY"], "${{ needs.deploy.result }}")
        self.assertEqual(env["FINISH_WHEN"], "${{ inputs.finish-when }}")
        self.assertEqual(next(st["name"] for st in finish["steps"] if st.get("id") == "unlock"), "Release the release lock")
        names = [st.get("name", "") for st in doc["jobs"]["deploy"]["steps"]]
        for name in (nr.LIVE_STEP, nr.SAID_STEP):   # read back from the jobs API by name
            self.assertEqual(sum(n.startswith(name) for n in names), 1, name)
        self.assertEqual(env["STATUS"], "${{ steps.ready.outcome }}")
        self.assertEqual(env["TAG"], "${{ steps.tag.outcome }}")
        self.assertEqual(env["TAG_NOTE"], "${{ steps.tag.outputs.note }}")
        ready = [st for st in steps if st.get("id") == "ready"]
        self.assertEqual(len(ready), 1)
        self.assertIn("/api/status", ready[0]["run"])
        self.assertNotIn("outputs.token", json.dumps(env))  # never the lock token (a step env is shown in the log)
        self.assertGreater(ids.index("results"), next(i for i, st in enumerate(steps) if st.get("name") == "Release the release lock"))

    def test_the_results_step_appends_this_jobs_status_to_the_needs(self):
        run = next(st for st in load("release-ecs.yml")["jobs"]["finish"]["steps"] if st.get("id") == "results")["run"]
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            subprocess.run(["bash", "-e", "-c", run], check=True, env={**os.environ, "GITHUB_OUTPUT": str(out),
                           "NEEDS": '[\n  "success",\n  "skipped"\n]', "JOB_STATUS": "failure"})
            self.assertEqual(out.read_text(), 'results=["success", "skipped", "failure"]\n')
        self.assertEqual(nr.result_of(base_env(RESULTS='["success", "skipped", "failure"]')), "FAILED")

    def test_an_in_progress_finish_job_names_its_failed_step_never_the_tag_step(self):
        jobs = [{"name": "release / deploy", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "release / finish", "status": "in_progress", "conclusion": None,
                 "steps": [{"name": "Tag the released commit v<version> (idempotent; never moves a tag)", "conclusion": "failure"},
                           {"name": "Smoke", "conclusion": "failure"}]}]
        self.assertEqual(nr.failed_step(jobs), "release / finish / Smoke")
        jobs[1]["steps"] = jobs[1]["steps"][:1]
        self.assertEqual(nr.failed_step(jobs), "")

    def test_release_notify_sends_nothing_for_prod_itself(self):
        # F657: the header and AGENTS.md say no notice for prod; the guard is in the shared workflow, not left to the caller.
        job = load("release-notify.yml")["jobs"]["notify"]
        self.assertEqual(job["if"], "${{ inputs.environment != 'prod' }}")

    def test_fail_open_policy_only_the_notify_jobs_continue_on_error_in_release_workflows(self):
        for name in RELEASE_WORKFLOWS:
            for job_id, job in load(name)["jobs"].items():
                found = "continue-on-error" in job or any("continue-on-error" in st for st in job.get("steps") or [])
                self.assertEqual(found, (name, job_id) in FAIL_OPEN, (name, job_id))
                allowed = FAIL_OPEN_STEPS.get((name, job_id))
                if allowed is not None:
                    self.assertNotIn("continue-on-error", job, (name, job_id))
                    flagged = {st.get("id") for st in job.get("steps") or [] if "continue-on-error" in st}
                    self.assertEqual(flagged, allowed, (name, job_id))


    def test_the_header_says_prod_has_no_notice_on_purpose(self):
        # F650: the spec did not exclude prod; the header says the exclusion is deliberate and why.
        header = (WORKFLOWS / "release-ecs.yml").read_text(encoding="utf-8").split("\nname: release-ecs\n")[0]
        self.assertIn("No notice for prod, on purpose", header)
        self.assertIn("promote.yml", header.split("No notice for prod, on purpose")[1][:300])

    def test_agents_md_lists_the_notify_workflow_and_the_fail_open_policy(self):
        # F647, F650: the layout names release-notify.yml, the notify job and FAIL_OPEN.
        agents = (WORKFLOWS.parent.parent / "AGENTS.md").read_text(encoding="utf-8")
        layout = agents.split("## Build kit")[0]
        for needle in ("release-notify.yml", "scripts/notify_release.py", "FAIL_OPEN", "`notify`"):
            self.assertIn(needle, layout, needle)


if __name__ == "__main__":
    unittest.main()
