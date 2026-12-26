"""Shape tests for .github/workflows/build-image.yml (T356 S11, Contract 4): build once per tree, scan and boot before
any push, push/sign/attest only with push: true, tag tree-<tree sha>, labels revision and tree."""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEXT = (ROOT / ".github/workflows/build-image.yml").read_text(encoding="utf-8")
WF = yaml.safe_load(TEXT)
CALL = WF[True]["workflow_call"]
BUILD = WF["jobs"]["build"]
WEB = WF["jobs"]["build-web"]
STEPS = BUILD["steps"]


def index(pred) -> int:
    hits = [i for i, s in enumerate(STEPS) if pred(s)]
    assert len(hits) == 1, hits
    return hits[0]


def named(part: str) -> int:
    return index(lambda s: part in str(s.get("name", "")))


def uses(action: str) -> int:
    return index(lambda s: str(s.get("uses", "")).startswith(action + "@"))


class SmokeToken(unittest.TestCase):
    def test_optional_secret_reaches_only_the_smoke_step(self):
        self.assertIs(CALL["secrets"]["smoke-token"]["required"], False)
        for job in (BUILD, WEB):
            hits = [s for s in job["steps"] if "secrets.smoke-token" in str(s)]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["env"]["SMOKE_TOKEN"], "${{ secrets.smoke-token }}")
            self.assertIn("Boot the built image", hits[0]["name"])
        self.assertEqual(TEXT.count("secrets.smoke-token"), 1, "only in the one shared step list")
        self.assertNotIn("secrets.smoke-token", str(WF.get("env")))


class Inputs(unittest.TestCase):
    def test_inputs_and_outputs(self):
        self.assertEqual(sorted(CALL["inputs"]), ["context", "environment", "image", "push", "role-to-assume", "runner",
                                                  "save", "signing-key", "smoke-script"])
        self.assertTrue(CALL["inputs"]["image"]["required"])
        self.assertIs(CALL["inputs"]["push"]["default"], False, "until S12 is applied nothing is pushed by default")
        self.assertEqual(sorted(CALL["outputs"]), ["digest", "image-ref", "pushed", "tag", "tree"])
        for name, out in CALL["outputs"].items():
            self.assertEqual(out["value"], f"${{{{ jobs.build.outputs.{name} || jobs.build-web.outputs.{name} }}}}")

    def test_web_alone_reads_packages(self):
        self.assertEqual(BUILD["if"], "${{ inputs.image != 'web' }}")
        self.assertEqual(WEB["if"], "${{ inputs.image == 'web' }}")
        self.assertNotIn("packages", BUILD["permissions"])
        self.assertEqual(WEB["permissions"]["packages"], "read")
        self.assertEqual(WEB["steps"], STEPS)
        self.assertEqual(WEB["outputs"], BUILD["outputs"])
        self.assertEqual(WF["permissions"], {})


class Order(unittest.TestCase):
    def test_build_scan_smoke_then_push_sign_verify(self):
        build, trivy = named("Build for ARM64"), uses("aquasecurity/trivy-action")
        smoke, push = named("Boot the built image"), named("Push tree-")
        sign, done = named("sign and attest"), index(lambda s: s.get("id") == "done")
        self.assertLess(build, trivy)
        self.assertLess(trivy, smoke)
        self.assertLess(smoke, push, "nothing unproven is pushed")
        self.assertLess(push, sign)
        self.assertLess(sign, done)

    def test_push_sign_and_aws_only_with_push(self):
        for i in (uses("aws-actions/configure-aws-credentials"), named("The tree's image in ECR"), named("Push tree-"),
                  uses("sigstore/cosign-installer")):
            self.assertTrue(str(STEPS[i]["if"]).startswith("${{ inputs.push"), STEPS[i])
        for i in (named("Install syft"), named("sign and attest")):
            self.assertEqual(STEPS[i]["if"], "${{ inputs.push && steps.ecr.outputs.found == '' }}")

    def test_a_tree_already_pushed_is_not_rebuilt(self):
        for i in (named("Build for ARM64"), uses("aquasecurity/trivy-action"), uses("docker/setup-buildx-action")):
            self.assertIn("steps.ecr.outputs.found == ''", STEPS[i]["if"])


class Identity(unittest.TestCase):
    def test_tag_and_labels(self):
        run = STEPS[named("Image identity")]["run"]
        self.assertIn("tree=$(git rev-parse 'HEAD^{tree}')", run)
        self.assertIn('echo "tag=tree-${tree}"', run)
        build = STEPS[named("Build for ARM64")]["run"]
        self.assertIn('--label "org.opencontainers.image.revision=${COMMIT}"', build)
        self.assertIn('--label "info.onepeek.tree=${TREE}"', build)
        self.assertIn("--platform linux/arm64", build)
        self.assertIn("--load", build)
        self.assertNotIn("--push", build, "the push is its own step, after the scan and the smoke")

    def test_push_needs_role_and_key(self):
        self.assertIn('push: true needs role-to-assume', STEPS[named("Image identity")]["run"])

    def test_signature_sbom_and_build_record(self):
        run = STEPS[named("sign and attest")]["run"]
        self.assertIn("--registry-referrers-mode=oci-1-1", run)
        self.assertIn("--type spdxjson", run)
        self.assertIn("build-record.json", run)
        for key in ("RUN_ID", "WORKFLOW_REF", "GIT_REF", "COMMIT", "TREE"):
            self.assertIn(key, run)
        self.assertIn("cosign verify", STEPS[index(lambda s: s.get("id") == "done")]["run"])

    def test_trivy_waivers_and_severity(self):
        trivy = STEPS[uses("aquasecurity/trivy-action")]["with"]
        self.assertEqual((trivy["severity"], trivy["exit-code"]), ("CRITICAL", "1"))
        self.assertEqual(trivy["image-ref"], "${{ steps.id.outputs.local }}")
        self.assertEqual(trivy["trivyignores"], "${{ steps.waiver.outputs.file }}")


class Safety(unittest.TestCase):
    def test_no_expression_inside_a_run_block(self):
        for s in STEPS:
            self.assertNotIn("${{", s.get("run", ""), s.get("name"))

    def test_actions_pinned_by_sha(self):
        for s in STEPS:
            if "uses" in s:
                self.assertRegex(s["uses"], r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")

    def test_paths_stay_in_the_repository(self):
        run = STEPS[named("Image identity")]["run"]
        self.assertIn('[[ "/${p}/" == */../* ]]', run)
        self.assertIn('[[ "${p}" == /* ]]', run)

    def test_runner_forms(self):
        form = "${{ inputs.runner == 'canary' && 'onepeek-arm64-canary' || 'onepeek-arm64' }}"
        self.assertEqual((BUILD["runs-on"], WEB["runs-on"]), (form, form))
        self.assertLessEqual(BUILD["timeout-minutes"], 60)

    def test_the_release_builds_only_through_this_workflow(self):
        # T356 S7: release-ecs.yml has no build step of its own any more; its build fallback calls this workflow.
        # The one exception is build-extra (T382, decision 1547): the sandbox image, and no other, which no dev build makes.
        release = yaml.safe_load((ROOT / ".github/workflows/release-ecs.yml").read_text(encoding="utf-8"))
        self.assertTrue(release["jobs"]["build"]["uses"].startswith("OnePeek/.github/.github/workflows/build-image.yml@"))
        steps = [s for name, job in release["jobs"].items() if name != "build-extra" for s in job.get("steps") or []]
        for marker in ("docker buildx build", "docker/build-push-action", "syft ", "cosign sign", "cosign attest"):
            self.assertFalse(any(marker in str(s.get("run", "")) + str(s.get("uses", "")) for s in steps), marker)
        extra = [str(s.get("run", "")) for s in release["jobs"]["build-extra"]["steps"]]
        self.assertEqual([r.count("docker buildx build") for r in extra if "docker buildx build" in r], [1])
        images = {s["env"]["IMAGE"] for s in release["jobs"]["build-extra"]["steps"] if "IMAGE" in (s.get("env") or {})}
        self.assertEqual(images, {"sandbox"})


class LayerCache(unittest.TestCase):
    """T411/T416: the layer cache lives in <name>/buildcache-<owner>:<image> (onepeek-infra modules/aws/ecr build_caches),
    never in the image repository. Runs the real build step with a stub docker."""
    REGISTRY = "111111111111.dkr.ecr.ap-south-1.amazonaws.com"

    def build(self, image: str, registry: str = REGISTRY) -> tuple[subprocess.CompletedProcess, list[str]]:
        script = STEPS[named("Build for ARM64")]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            stub, calls = pathlib.Path(tmp, "docker"), pathlib.Path(tmp, "calls")
            stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{calls}"\n', encoding="utf-8")
            stub.chmod(0o755)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "IMAGE": image, "CONTEXT": ".", "LOCAL": "l:t", "TREE": "a" * 40,
                   "COMMIT": "b" * 40, "SHORT": "sha-" + "b" * 12, "REGISTRY": registry, "NAME": "onepeek-preprod", "NPM_TOKEN": ""}
            proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                  env=env, capture_output=True, text=True)
            return proc, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    @staticmethod
    def flag(calls: list[str], name: str) -> list[str]:
        return [value for key, value in zip(calls, calls[1:]) if key == name]

    def test_each_image_uses_its_owners_cache_repository(self):
        for image, owner in (("backend", "backend"), ("sandbox", "backend"), ("web", "web")):
            proc, calls = self.build(image)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ref = f"type=registry,ref={self.REGISTRY}/onepeek-preprod/buildcache-{owner}:{image}"
            self.assertEqual(self.flag(calls, "--cache-from"), [ref])
            self.assertEqual(self.flag(calls, "--cache-to"),
                             [ref + ",mode=max,image-manifest=true,oci-mediatypes=true,ignore-error=true"])   # best effort
            self.assertNotIn("::notice::", proc.stdout)

    def test_an_image_of_no_owner_builds_without_a_cache_and_says_so(self):
        for image in ("web-server", "gateway"):
            proc, calls = self.build(image)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(calls[:2], ["buildx", "build"])
            self.assertNotIn("cache", " ".join(calls))
            self.assertIn(f"::notice::{image} has no build cache repository", proc.stdout)

    def test_no_cache_without_the_build_role(self):
        proc, calls = self.build("backend", registry="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls[:2], ["buildx", "build"])
        self.assertNotIn("cache", " ".join(calls))

    def test_no_workflow_uses_an_image_repositorys_own_cache_tag(self):
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r":buildcache\b", path.name)


class ResultStep(unittest.TestCase):
    """T403: run the real 'Result (verify the pushed signature)' script the way GitHub does (bash -eo pipefail), with a
    stub cosign, for a fresh push (FOUND empty), a reused tree (FOUND set) and no push."""

    def run_step(self, pushed: str, found: str) -> tuple[subprocess.CompletedProcess, str]:
        script = STEPS[named("Result (verify the pushed signature)")]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            stub = pathlib.Path(tmp, "cosign")
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
            out, summary = pathlib.Path(tmp, "out"), pathlib.Path(tmp, "summary")
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "PUSHED": pushed, "FOUND": found,
                   "REF": "r.example/web@sha256:abc", "DIGEST": "sha256:abc", "LOCAL": "web:local",
                   "SIGNING_KEY": "awskms:///alias/k", "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
            proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                  env=env, capture_output=True, text=True)
            return proc, out.read_text(encoding="utf-8") if out.exists() else ""

    def test_a_fresh_push_passes(self):
        proc, out = self.run_step("true", "")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pushed=true", out)
        self.assertIn("signed and verified.", proc.stdout)
        self.assertNotIn("reused", proc.stdout)

    def test_a_reused_tree_says_so(self):
        proc, _ = self.run_step("true", "true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("(reused: this tree was pushed before)", proc.stdout)

    def test_no_push(self):
        proc, out = self.run_step("false", "")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pushed=false", out)

    def test_no_bare_test_in_a_command_substitution(self):
        # `$([ cond ] && echo x)` with no `||` exits 1 under bash -e when cond is false.
        for job in ("build-image.yml", "release-ecs.yml"):
            text = (ROOT / ".github/workflows" / job).read_text(encoding="utf-8")
            bad = [line.strip() for line in text.splitlines()
                   if re.search(r"\$\(\[[^\]]*\]\s*&&", line) and "||" not in line]
            self.assertEqual(bad, [], job)


if __name__ == "__main__":
    unittest.main()
