"""Tests of the growth guard (scripts/stage_budget.py, its steps in ready.yml and release-notify.yml; T411)."""
import contextlib
import http.server
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import stage_budget as sb  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def item(name, minutes, conclusion="success", status="completed", **more):
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": "2026-12-25T10:00:00Z",
            "completed_at": f"2026-12-25T10:{minutes:02d}:00Z", **more}


JOBS = [
    item("tests (1)", 4), item("tests (2)", 9), item("tests-slow", 50), item("e2e", 0, "skipped"),
    item("release / deploy", 12, steps=[item("Wait: 100% stable", 11), item("Smoke", 1), item("Put back", 0, "skipped")]),
    {"name": "ci / ready", "status": "in_progress", "conclusion": None, "started_at": "2026-12-25T10:00:00Z", "completed_at": None},
]


@contextlib.contextmanager
def api(jobs, code=200, body=None):
    """A stand-in jobs API; yields its URL and the paths it was asked for."""
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            page = int(self.path.rsplit("page=", 1)[1])
            out = body if body is not None else json.dumps(
                {"total_count": len(jobs), "jobs": jobs[(page - 1) * 100:page * 100]}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", asked
    finally:
        server.shutdown()
        server.server_close()


def guard(budgets, url="http://127.0.0.1:9", **over):
    """(exit code, log, run summary, outputs) of one run."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "stage-budgets.yaml")
        if budgets is not None:
            path.write_text(budgets)
        env = {"BUDGETS": str(path), "GH_TOKEN": "t", "GITHUB_API_URL": url, "GITHUB_REPOSITORY": "OnePeek/x",
               "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_STEP_SUMMARY": str(Path(d, "summary")),
               "GITHUB_OUTPUT": str(Path(d, "output")), **over}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sb.main(env)
        read = lambda name: Path(d, name).read_text() if Path(d, name).exists() else ""  # noqa: E731
        return code, out.getvalue(), read("summary"), read("output")


class Guard(unittest.TestCase):
    def test_an_overrun_warns_and_gives_a_row_and_the_notice_line(self):
        with api(JOBS) as (url, asked):
            code, log, summary, output = guard('tests: 5m\nrelease / deploy: 20m\n"release / deploy / Wait: 100% stable": 600s\n', url)
        self.assertEqual(code, 0)
        self.assertEqual(log.count("::warning::"), 2, log)
        self.assertIn("::warning::stage-budget: tests took 9m 00s, over its budget of 5m 00s", log)
        self.assertIn("Wait: 100%25 stable took 11m 00s", log)
        self.assertIn("| tests | 9m 00s | 5m 00s |", summary)
        self.assertNotIn("| release / deploy |", summary)
        self.assertEqual(output, "line=tests 9m 00s (budget 5m 00s); "
                                 "release / deploy / Wait: 100% stable 11m 00s (budget 10m 00s)\n")
        self.assertEqual(asked, ["/repos/OnePeek/x/actions/runs/7/attempts/2/jobs?per_page=100&page=1"])

    def test_within_budget_is_quiet(self):
        with api(JOBS) as (url, _):
            code, log, summary, output = guard("tests: 9m\n", url)
        self.assertEqual((code, summary, output), (0, "", ""))
        self.assertNotIn("::", log)

    def test_skipped_running_and_absent_stages_are_only_listed(self):
        with api(JOBS) as (url, _):
            _, log, summary, _ = guard("e2e: 1s\nci: 1s\nrelease / deploy / Put back: 0s\nnope: 1s\n", url)
        self.assertIn("no finished job or step in this run: e2e; ci; release / deploy / Put back; nope", log)
        self.assertEqual(summary, "")

    def test_over_a_hundred_jobs_take_two_calls_and_never_more(self):
        for count, calls in ((100, 1), (101, 2), (350, 2)):
            jobs = [item(f"j{i}", 1) for i in range(count - 1)] + [item("last", 3)]
            with api(jobs) as (url, asked):
                _, log, _, _ = guard("last: 1m\n", url)
            self.assertEqual(len(asked), calls, count)
            self.assertEqual("::warning::" in log, count <= 200, count)

    def test_every_error_is_not_checked_and_exit_0(self):
        with api(JOBS, code=403) as (url, _):
            code, log, summary, _ = guard("tests: 1m\n", url)
        self.assertEqual((code, summary), (0, ""))
        self.assertIn("not checked", log)
        self.assertIn("the job needs actions: read", log)
        for body in (b"not json", b"[]", b"{}", b'{"total_count": 1, "jobs": [7]}'):
            with api([], body=body) as (url, _):
                code, log, _, _ = guard("tests: 1m\n", url)
            self.assertEqual(code, 0, body)
            self.assertIn("not checked", log, body)
        for budgets in (None, "", "# none\n"):
            code, log, _, _ = guard(budgets)
            self.assertEqual(code, 0, budgets)
            self.assertIn("not checked", log, budgets)
        self.assertIn("not checked", guard("tests: 1m\n")[1])  # nothing listens
        self.assertIn("not checked", guard("tests: 1m\n", BUDGETS="")[1])

    def test_an_unwritable_summary_still_exits_0(self):
        with api(JOBS) as (url, _):
            code, log, _, _ = guard("tests: 1m\n", url, GITHUB_STEP_SUMMARY="/nonexistent/summary")
        self.assertEqual(code, 0)
        self.assertIn("::warning::", log)

    def test_the_script_exits_0_with_no_environment(self):
        done = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/stage_budget.py")], env={}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("not checked", done.stdout)


class BudgetFile(unittest.TestCase):
    def test_names_units_quotes_and_comments_read_as_yaml_reads_them(self):
        text = ('---\n# all of it\ntests: 6m\nrelease / deploy: 90s   # a job\n"a / Wait: stable #2": 4m\n'
                "'b (1)': 1m\n\nSmoke test (x) v<1>: 30s\n")
        budgets, bad = sb.parse(text)
        self.assertEqual(bad, [])
        self.assertEqual(budgets, {"tests": 360, "release / deploy": 90, "a / Wait: stable #2": 240, "b (1)": 60,
                                   "Smoke test (x) v<1>": 30})
        self.assertEqual(list(yaml.safe_load(text)), list(budgets))

    def test_a_line_it_cannot_read_warns_and_the_rest_is_checked(self):
        with api(JOBS) as (url, _):
            code, log, _, _ = guard("tests: 6\njobs:\ntests: 5m\n", url)
        self.assertEqual(code, 0)
        self.assertIn("line 1 is not", log)
        self.assertIn("line 2 is not", log)
        self.assertIn("tests took 9m 00s", log)


class Workflows(unittest.TestCase):
    def step(self, name, job):
        steps = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"][job]["steps"]
        (found,) = [s for s in steps if "stage_budget.py" in str(s.get("run"))]
        return found, steps

    def test_ready_runs_it_only_when_asked_and_it_never_blocks(self):
        step, steps = self.step("ready.yml", "ready")
        self.assertEqual(step["if"], "${{ !cancelled() && inputs.budgets != '' }}")
        self.assertIs(step["continue-on-error"], True)
        self.assertEqual(step["timeout-minutes"], 1)
        self.assertEqual(step["run"], "python3 -I _shared/scripts/stage_budget.py")
        self.assertEqual(step["env"], {"BUDGETS": "${{ inputs.budgets }}", "GH_TOKEN": "${{ github.token }}"})
        self.assertGreater(steps.index(step), next(i for i, s in enumerate(steps) if "ready.py" in str(s.get("run"))))

    def test_readys_token_is_the_callers_so_actions_read_stays_optional(self):
        # A called workflow that asks for actions: read fails to start under a caller that does not grant it, and one
        # that asks for less drops what the caller granted. No permissions block: the caller's grant applies as it is.
        doc = yaml.safe_load((WORKFLOWS / "ready.yml").read_text())
        self.assertNotIn("permissions", doc)
        self.assertNotIn("permissions", doc["jobs"]["ready"])
        self.assertEqual(doc[True]["workflow_call"]["inputs"]["budgets"]["default"], "")

    def test_only_the_guard_step_of_ready_sees_the_token(self):
        _, steps = self.step("ready.yml", "ready")
        self.assertEqual(sum("github.token" in json.dumps(s) for s in steps), 1)

    def test_the_release_notice_gets_the_line(self):
        step, steps = self.step("release-notify.yml", "notify")
        self.assertIs(step["continue-on-error"], True)
        self.assertEqual(steps[-1]["env"]["BUDGET_LINE"], "${{ steps.%s.outputs.line }}" % step["id"])


if __name__ == "__main__":
    unittest.main()
