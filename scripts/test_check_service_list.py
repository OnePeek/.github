import shutil
import tempfile
import unittest
from pathlib import Path

import check_service_list as c

ROOT = Path(__file__).resolve().parents[1]
CHECKOUT = """      - uses: actions/checkout@x
        with:
          repository: OnePeek/.github
          ref: ${{ job.workflow_sha }}
          path: _gh
          sparse-checkout: |
            actions/release-lock
"""
JOB = "jobs:\n  j:\n    steps:\n" + CHECKOUT + "      - uses: ./_gh/actions/release-lock\n        with: {mode: take}\n"
RENDER = "# --- render-taskdef begin (x) ---\n# render() { :; }\n# --- render-taskdef end ---\n"
BLOCK = RENDER + JOB
OPERATE = "on:\n  options:\n    # service-list begin\n    options: [all, api]\n    # service-list end\n" + RENDER + JOB
LOCK = JOB
SERVICES = "services:\n  api: {triggers: [request]}\n  migrate: {triggers: [migration]}\n"


class T(unittest.TestCase):
    def run_check(self, operate, release=BLOCK, services=SERVICES, *extra, lock=LOCK):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d)
            if lock is not None:
                (w / "release-lock.yml").write_text(lock)
            (w / "operate.yml").write_text(operate)
            (w / "release-ecs.yml").write_text(release)
            (w / "s.yaml").write_text(services)
            return c.main(["--workflows", d, "--lock", str(ROOT / "actions/release-lock/lock.sh"), "--services-file", str(w / "s.yaml"), *extra])

    def test_in_step(self):
        self.assertEqual(self.run_check(OPERATE), 0)

    def test_new_service_drifts(self):
        self.assertEqual(self.run_check(OPERATE, services=SERVICES + "  web: {triggers: [request]}\n"), 1)

    def test_render_function_differs(self):
        self.assertEqual(self.run_check(OPERATE, release=BLOCK.replace("render() { :; }", "render() { echo; }")), 1)

    def test_a_workflow_that_does_not_use_the_lock_is_refused(self):
        self.assertEqual(self.run_check(OPERATE, release=RENDER + "jobs: {}\n"), 1)
        self.assertEqual(self.run_check(OPERATE, lock=None), 1)


class OneLock(unittest.TestCase):
    """T411: one release lock, one put-back, one stability wait (actions/release-lock/lock.sh)."""

    def problems(self, name=None, old="", new="", lock=None) -> str:
        with tempfile.TemporaryDirectory() as d:
            for path in (ROOT / ".github/workflows").glob("*.yml"):
                shutil.copy(path, d)
            if name:
                text = (Path(d) / name).read_text(encoding="utf-8")
                self.assertIn(old, text)
                (Path(d) / name).write_text(text.replace(old, new, 1), encoding="utf-8")
            file = Path(d) / "lock.sh"
            file.write_text((ROOT / "actions/release-lock/lock.sh").read_text(encoding="utf-8") + (lock or ""), encoding="utf-8")
            return "\n".join(c.one_lock(Path(d), file))

    def test_the_shipped_workflows_pass(self):
        self.assertEqual(self.problems(), "")

    def test_a_pasted_block_or_function_is_refused_in_any_workflow(self):
        source = "          . _gh/actions/release-lock/lock.sh\n"
        for pasted, says in (("          # --- release-lock begin (x) ---\n", "a pasted release-lock block"),
                             ("          # --- stable-wait begin (x) ---\n", "a pasted stable-wait block"),
                             ("          lock_take() { :; }\n", "defines lock_take"), ("          rollout_wait() {  # x\n          :; }\n", "defines rollout_wait")):
            for name in ("release-ecs.yml", "operate.yml", "release-lock.yml"):
                self.assertIn(f"{name} ", self.problems(name, source, source + pasted), pasted)
                self.assertIn(says, self.problems(name, source, source + pasted))
        self.assertIn("ready.yml defines lock_finish", self.problems("ready.yml", "jobs:", "#\nx: |\n  lock_finish() { :; }\njobs:"))

    def test_a_call_without_the_one_copy_is_refused(self):
        for name in ("release-ecs.yml", "operate.yml", "release-lock.yml"):
            self.assertIn("without '. _gh/actions/release-lock/lock.sh'", self.problems(name, "          . _gh/actions/release-lock/lock.sh\n", ""))

    def test_another_action_or_a_checkout_at_another_commit_is_refused(self):
        self.assertIn("uses OnePeek/.github/actions/release-lock@dev", self.problems("operate.yml", "uses: ./_gh/actions/release-lock", "uses: OnePeek/.github/actions/release-lock@dev"))
        self.assertIn("no earlier checkout", self.problems("release-lock.yml", "ref: ${{ job.workflow_sha }}", "ref: dev"))

    def test_a_function_defined_twice_in_the_one_copy_is_refused(self):
        self.assertIn("defines lock_take more than once", self.problems(lock="lock_take() { :; }\n"))


if __name__ == "__main__":
    unittest.main()
