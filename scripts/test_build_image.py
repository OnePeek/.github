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
        smoke, push = named("Boot the built image"), named("Push the image by digest")
        sign, done = named("sign and attest"), index(lambda s: s.get("id") == "done")
        self.assertLess(build, trivy)
        self.assertLess(trivy, smoke)
        self.assertLess(smoke, push, "nothing unproven is pushed")
        self.assertLess(push, sign)
        tag = named("Tag it tree-")
        self.assertLess(sign, tag, "the tree- tag comes last: a run that dies earlier leaves nothing a release finds")
        self.assertLess(tag, done)

    def test_push_sign_and_aws_only_with_push(self):
        for i in (uses("aws-actions/configure-aws-credentials"), named("OnePeek/.github at"), named("image_identity.py out of"),
                  named("The tree's image in ECR"), uses("sigstore/cosign-installer")):
            self.assertTrue(str(STEPS[i]["if"]).startswith("${{ inputs.push"), STEPS[i])
        for i in (named("Push the image by digest"), named("Install syft"), named("sign and attest"), named("Tag it tree-")):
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
        self.assertEqual(trivy["ignore-unfixed"], False)

    def test_trivys_cache_outlives_the_push_steps_clean(self):
        # T411: actions/cache inside trivy-action saves this folder at the job's end, after the push step's `git clean`.
        trivy = STEPS[uses("aquasecurity/trivy-action")]["with"]
        self.assertEqual(trivy["cache-dir"], "${{ runner.temp }}/trivy-cache", "one fixed path: it is part of the cache's version")
        self.assertNotIn("cache", trivy, "the action's own cache stays on")
        self.assertFalse([s.get("name") for s in STEPS if "trivy-cache" in s.get("run", "")], "nothing removes it")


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
                   "COMMIT": "b" * 40, "SHORT": "sha-" + "b" * 12, "REGISTRY": registry, "RUNNER_TEMP": tmp, "NAME": "onepeek-preprod", "NPM_TOKEN": ""}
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


class TagLast(unittest.TestCase):
    """T411: the image is pushed by digest, and tree-<tree> goes on it only once it is signed, attested and verified. The
    real scripts run with stubs of docker and image_identity.py (its own rules: test_image_identity.py TagTree)."""
    REF = "111111111111.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/backend"
    DIGEST, CONFIG = "sha256:" + "d" * 64, "sha256:" + "c" * 64

    def run_step(self, name: str, env: dict, docker: str = "", identity: str = "", files: dict | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            temp = pathlib.Path(tmp)
            docker = 'if [ "$1" = login ]; then cat > /dev/null; fi\n' + docker   # reads the password, or the pipe breaks now and then
            for stub, body in (("docker", docker), ("aws", 'case "$*" in *get-caller-identity*) echo 111111111111;; *) echo pw;; esac')):
                (temp / stub).write_text(f'#!/bin/bash\necho "{stub} $*" >> "{tmp}/calls"\n{body}\n', encoding="utf-8")
                (temp / stub).chmod(0o755)
            (temp / "image_identity.py").write_text(identity, encoding="utf-8")
            for file, text in (files or {}).items():
                (temp / file).write_text(text, encoding="utf-8")
            out, work = temp / "out", temp / "work"   # its own checkout: the push step cleans the workspace
            git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
            work.mkdir()
            (work / "app.py").write_text("1\n", encoding="utf-8")
            for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
                subprocess.run([*git, *args], check=True, capture_output=True)
            (work / "app.py").write_text("changed by a smoke script\n", encoding="utf-8")
            (work / ".cache/trivy").mkdir(parents=True)
            (work / ".cache/trivy/db").write_text("x", encoding="utf-8")
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(out), "NAME": "onepeek-preprod",
                   "IMAGE": "backend", "TREE": "a" * 40, "SIGNING_KEY": "awskms:///alias/k", "AWS_REGION": "ap-south-1", **env}
            proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", STEPS[named(name)]["run"]],
                                  env=env, capture_output=True, text=True, cwd=work)
            read = lambda f: (temp / f).read_text(encoding="utf-8") if (temp / f).exists() else ""  # noqa: E731
            return proc, read("calls"), read("out")

    def push(self, loaded: str, config: str = CONFIG):
        meta = f'{{"containerimage.digest": "{self.DIGEST}", "containerimage.config.digest": "{config}"}}'
        docker = f"""case "$1" in image) echo {loaded};; buildx) echo "context: $(ls -A | tr '\\n' ' ')$(cat app.py)" >> "$RUNNER_TEMP/calls"; echo '{meta}' > "$RUNNER_TEMP/push.json";; esac"""
        return self.run_step("Push the image by digest", {"LOCAL": "l:t", "CONTEXT": ".", "REGISTRY": self.REF.split("/")[0]},
                             docker, files={"build-args": "--platform\0linux/arm64\0--label\0a=b c\0"})

    def test_the_scanned_image_is_pushed_without_any_tag(self):
        for loaded in (self.CONFIG, self.DIGEST):   # the image id is the config digest, or the manifest's with containerd's store
            proc, calls, out = self.push(loaded)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn(f"docker buildx build --platform linux/arm64 --label a=b c --output type=image,name={self.REF},push-by-digest=true,name-canonical=true,push=true", calls)
            self.assertNotRegex(calls, r"--tag|docker tag|docker push|--cache")
            self.assertEqual(out.split(), [f"digest={self.DIGEST}", f"ref={self.REF}@{self.DIGEST}"])

    def test_the_push_builds_from_the_clean_checkout(self):
        # Trivy leaves .cache/trivy in the workspace, which web's Dockerfile copies whole: another context, another image.
        self.assertIn("context: .git app.py 1\n", self.push(self.CONFIG)[1])

    def test_an_image_other_than_the_scanned_one_stops_unsigned(self):
        proc, _, out = self.push("sha256:" + "9" * 64)
        self.assertEqual((proc.returncode, out), (1, ""))
        self.assertIn("is not the image that was scanned", proc.stdout)

    def test_the_push_repeats_the_builds_own_arguments(self):
        run = STEPS[named("Build for ARM64")]["run"]
        self.assertIn("""printf '%s\\0' "${args[@]}" > "${RUNNER_TEMP}/build-args\"""", run)
        self.assertLess(run.index("--secret"), run.index("build-args"))
        self.assertLess(run.index("build-args"), run.index("--load"), "--load, --tag and the cache are the first build's only")
        self.assertEqual(STEPS[named("Push the image by digest")]["env"]["NPM_TOKEN"], STEPS[named("Build for ARM64")]["env"]["NPM_TOKEN"])

    def test_only_the_last_step_tags(self):
        self.assertEqual([i for i, s in enumerate(STEPS) if "image_identity.py\" tag" in str(s.get("run"))], [named("Tag it tree-")])
        self.assertFalse([s["name"] for s in STEPS if re.search(r"docker push|put-image", re.sub(r"#.*", "", s.get("run", "")))])

    def lookup(self, answer: str, code: int = 0):
        return self.run_step("The tree's image in ECR", {}, identity=f"import sys\nprint({answer!r})\nsys.exit({code})\n")

    def test_a_verified_image_is_found(self):
        proc, _, out = self.lookup(f"registry=r\nfound=true\ndigest={self.DIGEST}\nimage-ref={self.REF}@{self.DIGEST}\nreason=")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"found={self.DIGEST}\n", out)
        self.assertIn(f"image-ref={self.REF}@{self.DIGEST}\n", out)

    def test_no_image_or_one_that_does_not_verify_is_built(self):
        proc, _, out = self.lookup("found=false\nreason=no image tree-x in ECR")
        self.assertEqual((proc.returncode, out), (0, f"registry={self.REF.split('/')[0]}\n"))
        proc, _, out = self.lookup("found=false\nreason=tree-x (sha256:1): its signature does not verify")
        self.assertEqual((proc.returncode, out), (0, f"registry={self.REF.split('/')[0]}\n"))
        self.assertIn("::notice::", proc.stdout)
        self.assertIn("does not verify", proc.stdout)

    def test_an_unreadable_registry_stops(self):
        proc, _, out = self.lookup("", code=1)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("found=", out)

    def test_the_saved_image_is_the_one_whose_digest_is_output(self):
        # A found image, or the image of the run that won the tag, replaces the local one before the save.
        pull = STEPS[named("Pull the image")]
        self.assertEqual(pull["if"], "${{ inputs.save && inputs.push && (steps.ecr.outputs.found != '' || steps.tag.outputs.tagged == 'other') }}")
        self.assertEqual(pull["env"]["REF"], STEPS[index(lambda s: s.get("id") == "done")]["env"]["REF"])
        self.assertLess(named("Tag it tree-"), named("Pull the image"), "only the tag step knows who won")
        save, upload = named("Save the built image"), index(lambda s: (s.get("with") or {}).get("name") == "image-${{ inputs.image }}")
        self.assertEqual((STEPS[save]["if"], STEPS[upload]["if"]), ("${{ inputs.save }}", "${{ inputs.save }}"))
        self.assertLess(named("Pull the image"), save)
        self.assertLess(save, upload)
        proc, calls, _ = self.run_step("Pull the image", {"LOCAL": "onepeek-build/backend:tree-x", "REF": f"{self.REF}@{self.DIGEST}"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls.splitlines(), [f"docker pull --quiet --platform linux/arm64 {self.REF}@{self.DIGEST}",
                                              f"docker tag {self.REF}@{self.DIGEST} onepeek-build/backend:tree-x"])

    def test_the_result_is_the_tagged_or_found_image(self):
        env = STEPS[index(lambda s: s.get("id") == "done")]["env"]
        self.assertEqual(env["REF"], "${{ steps.tag.outputs.image-ref || steps.ecr.outputs.image-ref }}")
        self.assertEqual(env["DIGEST"], "${{ steps.tag.outputs.digest || steps.ecr.outputs.found }}")

    def test_the_shared_script_is_out_of_the_build_context(self):
        move = named("image_identity.py out of")
        self.assertLess(move, named("Build for ARM64"))
        self.assertIn("rm -rf _gh", STEPS[move]["run"])
        self.assertEqual(STEPS[named("OnePeek/.github at")]["with"]["ref"], "${{ job.workflow_sha }}")

    def test_a_workflow_commit_that_is_not_40_hex_stops_before_the_checkout(self):
        # An empty ref would silently check out the default branch's image_identity.py.
        at = named("This workflow's own commit")
        self.assertLess(at, named("OnePeek/.github at"))
        self.assertEqual((STEPS[at]["if"], STEPS[at]["env"]), ("${{ inputs.push }}", {"WORKFLOW_SHA": "${{ job.workflow_sha }}"}))
        for sha, code in (("a" * 40, 0), ("", 1), ("a" * 39, 1), ("a" * 41, 1), ("A" * 40, 1), ("dev", 1)):
            proc, _, _ = self.run_step("This workflow's own commit", {"WORKFLOW_SHA": sha})
            self.assertEqual(proc.returncode, code, sha)
            self.assertEqual(f"::error::job.workflow_sha is '{sha}', not a 40-character commit SHA" in proc.stdout, code == 1, sha)


class ResultStep(unittest.TestCase):
    """T403: run the real 'Result (verify the pushed signature)' script the way GitHub does (bash -eo pipefail), with a
    stub cosign, for a fresh push (FOUND empty), a reused tree (FOUND set) and no push."""

    def run_step(self, pushed: str, found: str, tagged: str = "") -> tuple[subprocess.CompletedProcess, str]:
        script = STEPS[named("Result (verify the pushed signature)")]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            stub = pathlib.Path(tmp, "cosign")
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
            out, summary = pathlib.Path(tmp, "out"), pathlib.Path(tmp, "summary")
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "PUSHED": pushed, "FOUND": found, "TAGGED": tagged, "TAG": "tree-x",
                   "REF": "r.example/web@sha256:abc", "DIGEST": "sha256:abc", "LOCAL": "web:local",
                   "SIGNING_KEY": "awskms:///alias/k", "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
            proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                  env=env, capture_output=True, text=True)
            return proc, out.read_text(encoding="utf-8") if out.exists() else ""

    def test_a_fresh_push_passes(self):
        for tagged in ("put", "keep"):
            proc, out = self.run_step("true", "", tagged)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("pushed=true", out)
            self.assertIn("signed and verified.", proc.stdout)
            self.assertNotIn("reused", proc.stdout)

    def test_an_unusable_tag_left_in_place_is_not_called_pushed(self):
        # `pushed` means: at tree-<tree>, signed. The image itself is in ECR, so its digest and ref are still given.
        proc, out = self.run_step("true", "", "none")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(out.splitlines(), ["image-ref=r.example/web@sha256:abc", "digest=sha256:abc", "pushed=false"])
        self.assertIn("tree-x stays on an unusable image", proc.stdout)

    def test_a_lost_race_says_whose_image_it_is(self):
        proc, out = self.run_step("true", "", "other")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pushed=true", out)
        self.assertIn("another run tagged this tree first", proc.stdout)

    def test_the_tag_steps_answer_reaches_the_result(self):
        env = STEPS[named("Result (verify the pushed signature)")]["env"]
        self.assertEqual((env["TAGGED"], env["TAG"]), ("${{ steps.tag.outputs.tagged }}", "${{ steps.id.outputs.tag }}"))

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
