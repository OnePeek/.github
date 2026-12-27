"""Tests of actions/contract/action.yml, run by fast-checks.yml (decision 153; delivery-pipelines §6.1
row "contract between repos"; the body moved to the composite action with decision 180, ruling R-S2i-1).
Run: python -m unittest discover -s scripts -p 'test_*.py'"""

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/fast-checks.yml"
ACTION = Path(__file__).resolve().parents[1] / "actions/contract/action.yml"
DOC = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
STEPS = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]


def step(name: str) -> dict:
    return next(s for s in STEPS if s.get("name", "").startswith(name))


def condition(s: dict, role: str, base: str = "dev") -> bool:
    """Evaluates the step's `if:` for a role and a base branch (the only forms used: none, or role and base_ref compared
    with a word, joined by &&)."""
    expr = str(s.get("if", "")).strip()
    if not expr:
        return True
    assert expr.startswith("${{ ") and expr.endswith(" }}"), expr
    asked = {"role": role, "base_ref": base}
    for term in expr[4:-3].split(" && "):
        match = re.fullmatch(r"inputs\.(role|base_ref) (==|!=) '(\w+)'", term)
        assert match, expr
        if (asked[match.group(1)] == match.group(3)) != (match.group(2) == "=="):
            return False
    return True


def run(name: str, env: dict[str, str], gh: str = "echo gh must not be called >&2; exit 9") -> tuple[subprocess.CompletedProcess[str], str]:
    """Runs a step with a stub `gh` (its calls are appended to <tmp>/calls; the body sees "$*")."""
    with tempfile.TemporaryDirectory() as d:
        output = Path(d, "output")
        stub = Path(d, "gh")
        stub.write_text(f'#!/bin/bash\necho "gh $*" >> "{d}/calls"\n{gh}\n')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        out = subprocess.run(["bash", "-eo", "pipefail", "-c", step(name)["run"]], capture_output=True, text=True,
                             env={**os.environ, **env, "OWNER": "OnePeek", "GITHUB_OUTPUT": str(output), "PATH": f"{d}:{os.environ['PATH']}"})  # fmt: skip
        calls = Path(d, "calls")
        out.calls = calls.read_text() if calls.exists() else ""  # type: ignore[attr-defined]
        return out, output.read_text() if output.exists() else ""


def checkouts(role: str, base: str = "dev") -> dict[str, str]:
    """{path: repository or 'this pull request'} for the checkouts a role runs."""
    found = {}
    for s in STEPS:
        if str(s.get("uses", "")).startswith("actions/checkout@") and condition(s, role, base):
            path = s["with"]["path"].replace("${{ inputs.role }}", role)
            found[path] = str(s["with"].get("repository", "this pull request")).split("/")[-1]
    return found


def resolve(role: str, base: str, head: str = "feature/x", gh: str | None = None) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    out, output = run("The other repos' ref", {"ROLE": role, "BASE_REF": base, "HEAD_REF": head}, *([gh] if gh else []))
    return out, dict(line.split("=", 1) for line in output.split())


SHA_BACKEND, SHA_WEB, SHA_INFRA = "b" * 40, "c" * 40, "d" * 40
# Open dev -> release pull requests: backend and infra have one, web has none.
OPEN_RELEASE_PRS = f"""case "$*" in
*repos/OnePeek/backend-service/pulls?state=open\\&base=release\\&head=OnePeek:dev*) echo {SHA_BACKEND};;
*repos/OnePeek/onepeek-infra/pulls?state=open\\&base=release\\&head=OnePeek:dev*) echo {SHA_INFRA};;
*repos/OnePeek/onepeek-web/pulls?state=open\\&base=release\\&head=OnePeek:dev*) ;;
*) echo "unexpected: $*" >&2; exit 9;;
esac"""


class OtherRef(unittest.TestCase):
    def test_dev_for_a_pull_request_into_dev(self):
        out, refs = resolve("infra", "dev")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(refs, {"backend": "dev", "web": "dev"})

    def test_a_release_pull_request_checks_each_other_repo_at_the_head_of_its_open_release_pull_request(self):
        # delivery-pipelines §6.1: the release candidate is the exact commit that repo's promotion ships, never a moving dev.
        out, refs = resolve("web", "release", "dev", OPEN_RELEASE_PRS)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(refs, {"backend": SHA_BACKEND, "infra": SHA_INFRA})
        self.assertEqual(resolve("backend", "release", "dev", OPEN_RELEASE_PRS)[1], {"web": "release", "infra": SHA_INFRA})

    def test_a_repo_with_no_open_release_pull_request_is_checked_at_release_what_runs(self):
        out, refs = resolve("infra", "release", "dev", OPEN_RELEASE_PRS)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(refs, {"backend": SHA_BACKEND, "web": "release"})
        self.assertNotIn("dev", refs.values())

    def test_only_the_dev_head_counts_as_the_release_candidate(self):
        out, _ = resolve("infra", "release", "dev", OPEN_RELEASE_PRS)
        self.assertEqual(out.calls.count("base=release&head=OnePeek:dev"), 2, out.calls)  # type: ignore[attr-defined]

    def test_an_unreadable_pull_request_list_fails_closed(self):
        out, refs = resolve("infra", "release", "dev", 'echo "HTTP 403: Resource not accessible" >&2; exit 1')
        self.assertEqual(out.returncode, 1)
        self.assertIn("release candidate is unknown", out.stdout)
        self.assertEqual(refs, {})

    def test_anything_but_one_commit_sha_fails_closed(self):
        for answer in ("echo " + SHA_BACKEND + "; echo " + SHA_WEB, "echo main"):
            out, _ = resolve("infra", "release", "dev", answer)
            self.assertEqual(out.returncode, 1, answer)

    def test_pull_requests_into_dev_never_ask_github(self):
        out, refs = resolve("backend", "dev")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(refs, {"web": "dev", "infra": "dev"})
        self.assertEqual(out.calls, "")  # type: ignore[attr-defined]

    def test_a_hotfix_pull_request_into_release_checks_the_other_repos_at_release(self):
        self.assertEqual(resolve("infra", "release", "hotfix/fix-x")[1], {"backend": "release", "web": "release"})

    def test_a_hotfix_branch_into_dev_is_still_dev(self):
        self.assertEqual(resolve("infra", "dev", "hotfix/fix-x")[1], {"backend": "dev", "web": "dev"})

    def test_any_other_base_or_role_refuses(self):
        self.assertEqual(resolve("backend", "main")[0].returncode, 1)
        self.assertEqual(resolve("docs", "dev")[0].returncode, 1)

    def test_event_inputs_never_inline_into_the_script(self):
        self.assertNotIn("${{", step("The other repos' ref")["run"])

    def test_every_other_repo_is_checked_out_at_its_own_ref_with_the_app_token(self):
        refs = {"onepeek-infra": "infra", "backend-service": "backend", "onepeek-web": "web"}
        for s in STEPS:
            if "repository" in s.get("with", {}):
                repo = s["with"]["repository"].split("/")[-1]
                released = s["with"]["path"] == "_released_backend"   # T435: always what runs, never the release candidate
                self.assertEqual(s["with"]["ref"], "release" if released else "${{ steps.ref.outputs." + refs[repo] + " }}")
                self.assertEqual(s["with"]["token"], "${{ steps.app.outputs.token }}")
                self.assertFalse(s["with"]["persist-credentials"])


class AppToken(unittest.TestCase):
    """Playbook §8a S6: the App token, scoped to the repos the job names; no other token (the old ORG_READ_TOKEN is retired)."""

    def test_the_app_token_names_the_three_repos_with_contents_and_pull_requests_read(self):
        app = next(s for s in STEPS if s.get("id") == "app")
        self.assertEqual(app["with"]["repositories"], "backend-service,onepeek-web,onepeek-infra")
        self.assertEqual((app["with"]["permission-contents"], app["with"]["permission-pull-requests"]), ("read", "read"))
        self.assertNotIn("if", app)  # the App is the only way: the token step always runs
        self.assertEqual(step("The other repos' ref")["env"]["GH_TOKEN"], "${{ steps.app.outputs.token }}")

    def test_the_secrets_are_the_two_app_ones_and_no_org_read_token(self):
        secrets = DOC["on"]["workflow_call"]["secrets"] if "on" in DOC else DOC[True]["workflow_call"]["secrets"]
        self.assertEqual({k: v["required"] for k, v in secrets.items()},
                         {"AGENTS_APP_CLIENT_ID": False, "AGENTS_APP_PRIVATE_KEY": False})

    def test_without_the_app_secrets_it_fails_and_no_other_token_is_read(self):
        out, _ = run("The agents' App secrets are passed", {"HAS_APP": "false"})
        self.assertEqual(out.returncode, 1)
        out, _ = run("The agents' App secrets are passed", {"HAS_APP": "true"})
        self.assertEqual(out.returncode, 0)
        self.assertNotIn("ORG_READ_TOKEN", WORKFLOW.read_text(encoding="utf-8"))
        self.assertNotIn("ORG_READ_TOKEN", ACTION.read_text(encoding="utf-8"))

    def test_the_workflow_passes_its_inputs_and_the_app_secrets_to_the_action(self):
        steps = DOC["jobs"]["fast"]["steps"]
        call = next(s for s in steps if s.get("uses") == "./_shared/actions/contract")
        self.assertEqual(call["with"], {"role": "${{ inputs.role }}", "base_ref": "${{ inputs.base_ref }}",
                                        "app-client-id": "${{ secrets.AGENTS_APP_CLIENT_ID }}",
                                        "app-private-key": "${{ secrets.AGENTS_APP_PRIVATE_KEY }}"})
        self.assertNotIn("secrets.", ACTION.read_text(encoding="utf-8"))  # a composite action reads inputs only


class ServiceListJob(unittest.TestCase):
    """workflow-lint.yml's service-list steps (in its `lint` job since decision 180) read onepeek-infra with the App token
    (S6); the drift step runs locally too (P5)."""

    def test_infra_is_read_with_the_app_token_and_the_drift_step_needs_no_secret(self):
        steps = yaml.safe_load((WORKFLOW.parent / "workflow-lint.yml").read_text(encoding="utf-8"))["jobs"]["lint"]["steps"]
        app = next(s for s in steps if s.get("id") == "app")
        self.assertEqual((app["with"]["repositories"], app["with"]["permission-contents"]), ("onepeek-infra", "read"))
        infra = next(s for s in steps if (s.get("with") or {}).get("path") == "_infra")
        self.assertEqual(infra["with"]["token"], "${{ steps.app.outputs.token }}")
        last = next(s for s in steps if s.get("id") == "service-list")
        self.assertNotIn("secrets.", str(last))
        self.assertIn("_infra/config/services.preprod.yaml", last["run"])


class Sides(unittest.TestCase):
    def test_each_role_checks_out_itself_at_the_pull_request_and_what_it_is_checked_against(self):
        self.assertEqual(checkouts("backend"), {"_backend": "this pull request", "_infra": "onepeek-infra"})
        self.assertEqual(checkouts("web"), {"_web": "this pull request", "_infra": "onepeek-infra"})
        self.assertEqual(checkouts("infra"), {"_infra": "this pull request", "_backend": "backend-service", "_web": "onepeek-web"})

    def test_the_checks_run_infras_one_contract_script_with_each_roles_sides(self):
        script = step("The contract between repos")["run"]
        self.assertIn('python _infra/scripts/contract.py --infra _infra "${sides[@]}"', script)
        self.assertIn("backend) sides=(--backend _backend) ;;", script)
        self.assertIn("web) sides=(--web _web) ;;", script)
        self.assertIn("infra) sides=(--backend _backend --web _web) ;;", script)
        self.assertIn("AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_CONFIG_FILE=/dev/null", script)

    def test_the_backend_is_synced_and_node_set_up_only_where_used(self):
        self.assertEqual([r for r in ("backend", "web", "infra") if condition(step("The backend's own environment"), r)], ["backend", "infra"])
        node = next(s for s in STEPS if str(s.get("uses", "")).startswith("actions/setup-node@"))
        self.assertEqual([r for r in ("backend", "web", "infra") if condition(node, r)], ["web", "infra"])
        self.assertEqual(node["with"]["node-version-file"], "_web/.node-version")


class ReleasedBackend(unittest.TestCase):
    """T435: an infra pull request into release is checked against the backend that runs too, because that one reads the
    new services file until the next backend release."""

    PATH = "_released_backend"

    def sides(self, role: str, base: str) -> str:
        """The arguments the last step gives contract.py, with a stub uvx that prints them."""
        with tempfile.TemporaryDirectory() as d:
            stub = Path(d, "uvx")
            stub.write_text('#!/bin/bash\necho "$*"\n')
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            out = subprocess.run(["bash", "-eo", "pipefail", "-c", step("The contract between repos")["run"]], capture_output=True, text=True,
                                 env={**os.environ, "ROLE": role, "BASE_REF": base, "PATH": f"{d}:{os.environ['PATH']}"})  # fmt: skip
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout.strip().split("contract.py ", 1)[1]

    def test_only_an_infra_pull_request_into_release_checks_out_the_released_backend(self):
        for role in ("backend", "web", "infra"):
            for base in ("dev", "release"):
                self.assertEqual(self.PATH in checkouts(role, base), (role, base) == ("infra", "release"), (role, base))
        self.assertEqual(checkouts("infra", "release")[self.PATH], "backend-service")

    def test_the_script_gets_it_exactly_when_it_is_checked_out(self):
        self.assertEqual(self.sides("infra", "release"), "--infra _infra --backend _backend --web _web --released-backend _released_backend")
        self.assertEqual(self.sides("infra", "dev"), "--infra _infra --backend _backend --web _web")
        self.assertEqual(self.sides("backend", "release"), "--infra _infra --backend _backend")
        self.assertEqual(self.sides("web", "release"), "--infra _infra --web _web")

    def test_the_step_reads_the_base_branch_the_caller_names(self):
        self.assertEqual(step("The contract between repos")["env"], {"ROLE": "${{ inputs.role }}", "BASE_REF": "${{ inputs.base_ref }}"})


if __name__ == "__main__":
    unittest.main()
