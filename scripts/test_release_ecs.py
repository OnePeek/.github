"""Steps of .github/workflows/release-ecs.yml, run for real with stub tools (aws-stack §16 "Settled from review round 2").
Run: python -m unittest discover -s scripts -p 'test_*.py'"""

import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lock_action_steps import ACTION, ACTION_DIR, LOCK_SH, USES, fetches_code, link_gh, script_of  # noqa: E402

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
RELEASE = yaml.safe_load((WORKFLOWS / "release-ecs.yml").read_text(encoding="utf-8"))
TEXT = (WORKFLOWS / "release-ecs.yml").read_text(encoding="utf-8")
OPERATE = (WORKFLOWS / "operate.yml").read_text(encoding="utf-8")
DIGEST = "sha256:" + "a" * 64
COMMIT = "sha-" + "f" * 12
ENV = {"NAME": "onepeek-preprod", "ENVIRONMENT": "preprod", "IMAGE": "backend", "MAIN": "backend", "VERSION": "1.2.3",
       "COMMIT": COMMIT, "NPM_TOKEN": "", "GITHUB_SHA": "f" * 40, "AWS_REGION": "ap-south-1",
       "LOCK_STABLE_POLL_SECONDS": "0"}  # fmt: skip


def step(job: str, name: str) -> str:
    return script_of(step_of(job, name))


def step_of(job: str, name: str) -> dict:
    return next(s for s in RELEASE["jobs"][job]["steps"] if s.get("name", "").startswith(name))


def step_condition(expr: str, ok: bool, inputs: dict, outcomes: dict, outputs: dict | None = None) -> bool:
    return bool(step_value(expr, ok, inputs, outcomes, outputs))


def step_value(expr: str, ok: bool, inputs: dict, outcomes: dict, outputs: dict | None = None):
    """An expression of a step evaluated the way Actions does: ok is the job's status so far, outcomes the earlier steps'."""
    e = expr.strip()
    e = e[3:-2] if e.startswith("${{") else e
    e = re.sub(r"steps\.([\w-]+)\.outcome", lambda m: repr(outcomes.get(m.group(1), "skipped")), e)
    e = re.sub(r"needs\.([\w-]+)\.outputs\.([\w-]+)", lambda m: repr((outputs or {}).get(m.group(2), "")), e)
    e = re.sub(r"inputs\.([\w-]+)", lambda m: repr(inputs[m.group(1)]), e)
    e = e.replace("success()", repr(ok)).replace("always()", "True").replace("!cancelled()", "True")
    e = e.replace("&&", " and ").replace("||", " or ")
    e = re.sub(r"!(?!=)", " not ", e)
    return eval(e, {"__builtins__": {}})  # noqa: S307  (the workflow's own expressions, in a test)


def limits_of(job: str) -> int:
    """The minutes a job's steps may take together: prepare refuses open-check with assets, so of those two only the longer counts."""
    steps = RELEASE["jobs"][job]["steps"]
    either = [s["timeout-minutes"] for s in steps if s.get("if") in ("${{ inputs.assets }}", "${{ inputs.open-check }}")]
    return sum(s.get("timeout-minutes", 0) for s in steps) - (sum(either) - max(either, default=0))


def needs_of(job: str) -> list[str]:
    n = RELEASE["jobs"][job].get("needs", [])
    return [n] if isinstance(n, str) else n


def run_step(script: str, aws: str, extra_env: dict[str, str] | None = None, files: dict[str, str] | None = None,
             extra_stubs: dict[str, str] | None = None, with_summary: bool = False):
    """Returns the result, every stub call, and what the step wrote to GITHUB_OUTPUT (and GITHUB_STEP_SUMMARY)."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        link_gh(root)
        stubs = {"aws": aws, "docker": "", "cosign": "", "curl": "", "sha256sum": "", "tar": "", **(extra_stubs or {})}
        for tool, body in stubs.items():
            f = root / tool
            # docker and cosign take a password on stdin (`aws ecr get-login-password | docker login --password-stdin`),
            # as the real tools do: a stand-in that exits without reading it gives the writer SIGPIPE (exit 141 under
            # pipefail), which raced on Linux (pitfall 11; .github #64 and #65 local CI, 2026-11-06). Only these two
            # drain it: a stub called inside a `while read` loop must not swallow the loop's input.
            drain = "if [ -p /dev/stdin ]; then cat >/dev/null; fi\n" if tool in ("docker", "cosign") else ""
            f.write_text(f'#!/bin/bash\n{drain}echo "{tool} $*" >> "{root}/calls"\n{body}\n')
            f.chmod(f.stat().st_mode | stat.S_IEXEC)
        for name, content in (files or {}).items():
            (root / name).write_text(content)
        out = subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL, env={
            **os.environ, **ENV, **(extra_env or {}), "PATH": f"{root}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(root / "output"), "GITHUB_STEP_SUMMARY": str(root / "summary"),
        })  # fmt: skip
        read = lambda n: (root / n).read_text() if (root / n).exists() else ""
        if with_summary:
            return out, read("calls"), read("output"), read("summary"), {n: read(n) for n in ("deployment.json", "status.json")}
        return out, read("calls"), read("output")


def aws_stub(ecr: str, digest: str = DIGEST, commit: str = COMMIT) -> str:
    return f"""case "$*" in
*sts*) echo 111111111111;;
*"ecr get-login-password"*) echo pw;;
*"ecr describe-images"*) {ecr};;
*"release/backend/digest"*) echo {digest};;
*"release/backend/commit"*) echo {commit};;
*"release/backend/version"*) echo "the version record must not be read" >&2; exit 9;;
esac"""


# describe-services as ECS answers it, for the stability poll (F661). ROLLOUT is a JSON list, one entry per poll of a
# service (the last repeats): "ERROR" (the call fails), "GARBLED" (not JSON), or the deployments, each
# [status, revision, rolloutState or null, running, desired]; "SVC" in a revision is the service's name.
DESCRIBE_PY = r"""import json, os, sys
svc = sys.argv[sys.argv.index("--services") + 1]
polls = json.loads(os.environ.get("ROLLOUT", '[[["PRIMARY", "f:1", "COMPLETED", 1, 1]]]'))
path = "polls-" + svc
n = int(open(path).read()) if os.path.exists(path) else 0
open(path, "w").write(str(n + 1))
poll = polls[min(n, len(polls) - 1)]
if poll == "ERROR":
    sys.stderr.write("An error occurred (ThrottlingException) when calling the DescribeServices operation\n"); sys.exit(254)
if poll == "GARBLED":
    print("not json"); sys.exit(0)
reasons = {"FAILED": "ECS deployment circuit breaker: tasks failed to start.", "IN_PROGRESS": "ECS deployment in progress.",
           "COMPLETED": "ECS deployment completed."}
deployments = []
for status, rev, state, running, desired, *dep_id in poll:
    d = {"status": status, "taskDefinition": "arn:aws:ecs:ap-south-1:111111111111:task-definition/" + rev.replace("SVC", svc),
         "runningCount": running, "desiredCount": desired, "pendingCount": max(desired - running, 0)}
    if dep_id:
        d["id"] = dep_id[0]
    if state:
        d["rolloutState"], d["rolloutStateReason"] = state, reasons[state]
    deployments.append(d)
events = [{"createdAt": "2026-11-14T22:%02d:00Z" % i, "message": "(service %s) event %d" % (svc, i)} for i in range(20)]
print(json.dumps({"services": [{"serviceName": svc, "deployments": deployments, "events": events}], "failures": []}))
"""
DESCRIBE = """*"describe-services"*"--output json"*) python3 ds.py "$@";;"""
STABLE_FN = re.search(r"# --- stable-wait begin[^\n]*\n.*?# --- stable-wait end ---\n", LOCK_SH, re.S).group(0)


IN_ECR = f"echo {DIGEST}"
NOT_IN_ECR = 'echo "An error occurred (ImageNotFoundException)" >&2; exit 254'
SANDBOX_KEY = "5" * 40
DEV_COMMIT = "sha-" + "1" * 12
BUILT = '{"containerimage.digest": "sha256:' + "b" * 64 + '"}'


class BuildExtra(unittest.TestCase):
    """T91 and T382 (decision 1547): the extra image `sandbox` is built, scanned, signed and recorded by the release
    itself, beside the main image (found or built), unless an earlier release did so for the same content (FoundExtra)."""
    job = RELEASE["jobs"]["build-extra"]
    known = step("build-extra", "Only known extra images")
    push = step("build-extra", "Build the sandbox image")
    record = step("build-extra", "Syft SPDX SBOM")
    REF = f"r/onepeek-preprod/sandbox@{DIGEST}"

    def build(self, ecr: str):
        # The metadata file sits in RUNNER_TEMP; the docker stand-in writes it, as buildx does.
        return run_step(self.push.replace("${RUNNER_TEMP}", "."), aws_stub(ecr),
                        {"IMAGE": "sandbox", "KEY": SANDBOX_KEY, "SANDBOX_BUILD": self.job["env"]["SANDBOX_BUILD"]}, files={"meta.json": BUILT})

    def sign(self, recorded: str = "none", cosign: str = ""):
        aws = f"""case "$*" in
*"ecr get-login-password"*) echo pw;;
*get-parameter*release/sandbox/digest*) echo {recorded};;
*get-parameter*release/sandbox/commit*) echo {COMMIT};;
esac"""
        script = self.record.replace("./syft", "syft")
        return run_step(script, aws, {"IMAGE": "sandbox", "REF": self.REF, "DIGEST": DIGEST, "SIGNING_KEY": "awskms:///alias/k"},
                        extra_stubs={"syft": "", "cosign": cosign})

    def test_an_unknown_extra_image_is_refused_before_anything_else(self):
        # delivery-pipelines §16: only the sandbox image has a Dockerfile location among the extra images.
        self.assertTrue(self.job["steps"][0]["name"].startswith("Only known extra images"))
        for extra in ("other", "sandbox, other", "sandbox2"):
            out, calls, _ = run_step(self.known, "", {"EXTRA": extra})
            self.assertEqual(out.returncode, 1, extra)
            self.assertIn("No Dockerfile location is defined for the extra image", out.stdout)
            self.assertEqual(calls, "")
        for extra in ("sandbox", " ", ","):
            self.assertEqual(run_step(self.known, "", {"EXTRA": extra})[0].returncode, 0, repr(extra))

    def test_the_sandbox_image_is_built_from_sandbox_parse_at_target_lambda(self):
        out, calls, output = self.build(NOT_IN_ECR)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"--image-ids imageTag={COMMIT}", calls)
        builds = [line for line in calls.splitlines() if "docker buildx build" in line]
        self.assertEqual(len(builds), 1, calls)
        self.assertTrue(builds[0].endswith(" --target lambda sandbox/parse"), builds[0])
        self.assertEqual(re.findall(r"--tag (\S+)", builds[0]), [f"111111111111.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/sandbox:{COMMIT}"])
        self.assertIn(f"org.opencontainers.image.version=1.2.3+{COMMIT}", builds[0])
        self.assertIn(f"--label info.onepeek.tree={SANDBOX_KEY} ", builds[0])
        self.assertIn(" --platform linux/arm64 --provenance=false ", builds[0])
        # The layer cache is the backend's own repository, tag sandbox (T416), written best effort.
        cache = "type=registry,ref=111111111111.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/buildcache-backend:sandbox"
        self.assertEqual(re.findall(r"--cache-from (\S+)", builds[0]), [cache])
        self.assertEqual(re.findall(r"--cache-to (\S+)", builds[0]), [cache + ",mode=max,image-manifest=true,oci-mediatypes=true,ignore-error=true"])
        self.assertIn("digest=sha256:" + "b" * 64, output)
        self.assertIn("built=true", output)

    def test_this_commits_image_is_reused_without_a_build(self):
        out, calls, output = self.build(IN_ECR)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("docker buildx", calls)
        self.assertIn(f"digest={DIGEST}", output)
        self.assertNotIn("built=", output)   # so it is not tagged tree-<key>: this run did not label it

    def test_any_other_ecr_answer_stops(self):
        out, calls, output = self.build('echo "AccessDeniedException" >&2; exit 254')
        self.assertEqual(out.returncode, 1)
        self.assertNotIn("docker buildx", calls)
        self.assertNotIn("digest=", output)

    def test_it_is_signed_verified_and_only_then_recorded(self):
        out, calls, output = self.sign()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        order = [calls.index(c) for c in ("cosign sign", "cosign attest", "cosign verify", "ssm put-parameter --name /onepeek/preprod/release/sandbox/digest",
                                          "ssm put-parameter --name /onepeek/preprod/release/sandbox/commit")]
        self.assertEqual(order, sorted(order))
        self.assertIn(f"sandbox={DIGEST}", output)

    def test_a_signed_and_recorded_image_is_not_signed_twice_but_verified(self):
        out, calls, output = self.sign(recorded=DIGEST)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("cosign sign", calls)
        self.assertIn("cosign verify", calls)
        self.assertIn(f"sandbox={DIGEST}", output)

    def test_a_signature_that_does_not_verify_records_nothing(self):
        out, calls, output = self.sign(cosign='case "$1" in verify) exit 1;; esac')
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("put-parameter", calls)
        self.assertNotIn("sandbox=", output)

    def test_the_scan_blocks_a_critical_finding_before_the_signature(self):
        names = [s.get("name") or s.get("uses", "") for s in self.job["steps"]]
        at = lambda start: next(i for i, n in enumerate(names) if n.startswith(start))  # noqa: E731
        self.assertLess(at("Build the sandbox image"), at("Trivy"))
        self.assertLess(at("Trivy"), at("Syft SPDX SBOM"))
        trivy = self.job["steps"][at("Trivy")]
        self.assertEqual((trivy["with"]["severity"], trivy["with"]["exit-code"], trivy["with"]["image-ref"]), ("CRITICAL", "1", "${{ steps.lookup.outputs.image-ref || steps.push.outputs.ref }}"))

    def test_its_digest_reaches_deploy_and_the_deployment_record(self):
        self.assertEqual(self.job["outputs"], {"sandbox": "${{ steps.promote.outputs.digest || steps.record.outputs.sandbox }}"})
        record = step_of("finish", "Deployment record")["env"]["DIGESTS"]
        self.assertEqual(RELEASE["jobs"]["deploy"]["env"]["DIGESTS"], record)
        self.assertIn("sandbox@${{ fromJSON(env.DIGESTS).sandbox }}", step_of("deploy", "Lambda sandbox")["env"]["SANDBOX_REF"])
        # The expression itself, evaluated as Actions' format() does: valid JSON with and without the extra image.
        main, tail = re.fullmatch(r"\$\{\{ format\('(.*?)', inputs\.image, .*? && format\('(.*?)', needs\.build-extra\.outputs\.sandbox\) \|\| ''\) \}\}", record).groups()
        for sandbox in ("", DIGEST):
            got = json.loads(main.format("backend", "sha256:m", tail.format(sandbox) if sandbox else ""))
            self.assertEqual(got, {"backend": "sha256:m", **({"sandbox": sandbox} if sandbox else {})})


class FoundExtra(unittest.TestCase):
    """T411: the sandbox image is found by its content (tree-<key>) and only scanned and promoted; anything else builds it.
    The steps run the real scripts/image_identity.py against a stand-in aws and cosign."""
    job = RELEASE["jobs"]["build-extra"]
    KEY_STEP, LOOKUP, PROMOTE, TAG = "The sandbox image's key", "The sandbox image of this content", "Promote the found image", "Tag the image this run built"
    REF = f"111111111111.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/sandbox@{DIGEST}"
    DENIED = 'echo "An error occurred (AccessDeniedException)" >&2; exit 254'

    def identity(self, name: str, tree_tag: str = IN_ECR, release_tag: str = IN_ECR, label: str = SANDBOX_KEY, cosign: str = "", **env):
        config = json.dumps({"config": {"Labels": {"info.onepeek.tree": label, "org.opencontainers.image.revision": "1" * 40}}})
        media = "application/vnd.oci.image.manifest.v1+json"
        manifest = json.dumps({"mediaType": media, "config": {"digest": "sha256:" + "c" * 64}})
        with tempfile.TemporaryDirectory() as d:
            for file, text in (("config", config), ("image", json.dumps({"images": [{"imageManifest": manifest, "imageManifestMediaType": media}]}))):
                Path(d, file).write_text(text)
            aws = f"""case "$*" in
*sts*) echo 111111111111;;
*"ecr get-login-password"*) echo pw;;
*"ecr describe-images"*imageTag=tree-*) {tree_tag};;
*"ecr describe-images"*imageTag=sha-*) {release_tag};;
*"ecr batch-get-image"*) cat {d}/image;;
*"ecr get-download-url-for-layer"*) echo file://{d}/config;;
esac"""
            env = {"IMAGE": "sandbox", "KEY": SANDBOX_KEY, "SIGNING_KEY": "awskms:///alias/k", "DIGEST": DIGEST, "RUNNER_TEMP": ".", **env}
            return run_step(step("build-extra", name), aws, env, extra_stubs={"cosign": cosign}, with_summary=True)

    def runs(self, found: bool, built: bool = True) -> list[str]:
        """The names of the steps whose `if` holds, with the lookup's and the push's outputs as given."""
        outputs = {"lookup.digest": DIGEST if found else "", "push.built": "true" if built and not found else ""}
        names = []
        for s in self.job["steps"]:
            e = re.sub(r"steps\.([\w-]+)\.outputs\.([\w-]+)", lambda m: repr(outputs[f"{m[1]}.{m[2]}"]), str(s.get("if", "true"))[3:-2] if "if" in s else "True")
            e = e.replace("contains(inputs.extra-images, 'sandbox')", "True").replace("&&", " and ")
            if eval(e, {"__builtins__": {}}):  # noqa: S307  (the workflow's own expressions, in a test)
                names.append(s.get("name") or s["uses"].split("@")[0])
        return names

    def test_the_key_follows_the_content_and_the_build_flags(self):
        def key(tree: str = "a" * 40, build: str = self.job["env"]["SANDBOX_BUILD"], git: str = "") -> tuple[int, str]:
            real = shutil.which("git")
            stub = f'if [ "$1" = rev-parse ]; then {git or "echo " + tree}; else exec {real} "$@"; fi'
            out, calls, output = run_step(step("build-extra", self.KEY_STEP), "", {"SANDBOX_BUILD": build}, extra_stubs={"git": stub})
            self.assertIn("git rev-parse HEAD:sandbox", calls)
            return out.returncode, output
        code, first = key()
        self.assertEqual(code, 0)
        self.assertRegex(first, r"\Akey=[0-9a-f]{40}\n\Z")
        self.assertEqual(key()[1], first)
        self.assertNotEqual(key(tree="b" * 40)[1], first)
        self.assertNotEqual(key(build="--platform linux/amd64 sandbox/parse")[1], first)
        code, output = key(git="exit 128")
        self.assertNotEqual(code, 0)
        self.assertEqual(output, "")

    def test_the_build_flags_have_one_place(self):
        self.assertEqual(self.job["env"], {"SANDBOX_BUILD": "--platform linux/arm64 --provenance=false --target lambda sandbox/parse"})
        self.assertNotIn("--target", step("build-extra", "Build the sandbox image"))

    def test_a_found_image_is_scanned_and_promoted_with_no_build(self):
        out, _, output, summary, _ = self.identity(self.LOOKUP)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(sorted(output.split()), [f"digest={DIGEST}", f"image-ref={self.REF}"])
        self.assertIn("no build", summary)
        out, calls, output, _, _ = self.identity(self.PROMOTE)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"digest={DIGEST}\n", output)   # the job's output `sandbox`, a digest as on the built path
        self.assertLess(calls.index("cosign verify"), calls.index("put-parameter"))
        for what, value in (("digest", DIGEST), ("commit", DEV_COMMIT)):
            self.assertIn(f"--name /onepeek/preprod/release/sandbox/{what} --type String --overwrite --value {value}", calls)
        steps = self.runs(found=True)
        at = lambda start: next(i for i, n in enumerate(steps) if n.startswith(start))  # noqa: E731
        order = [at("sigstore/cosign-installer"), at("OnePeek/.github at"), at(self.KEY_STEP), at(self.LOOKUP), at("Trivy"), at(self.PROMOTE)]
        self.assertEqual(order, sorted(order))
        for gone in ("docker/setup-buildx", "Build the sandbox image", "Cache the verified syft", "Install syft", "Syft SPDX", "Tag the image", "actions/upload-artifact"):
            self.assertFalse([n for n in steps if n.startswith(gone)], gone)

    def test_not_found_builds_and_tags_last(self):
        for case, text in (({"tree_tag": NOT_IN_ECR}, "no image tree-"), ({"label": "9" * 40}, "label is"), ({"cosign": "[ $1 != verify ]"}, "does not verify")):
            out, _, output, summary, _ = self.identity(self.LOOKUP, **case)
            self.assertEqual((out.returncode, output), (0, ""), (case, out.stderr))
            self.assertIn(text, summary)
        steps = self.runs(found=False)
        self.assertNotIn(self.PROMOTE, " ".join(steps))
        at = lambda start: next(i for i, n in enumerate(steps) if n.startswith(start))  # noqa: E731
        order = [at("docker/setup-buildx"), at("Build the sandbox image"), at("Trivy"), at("Install syft"), at("Syft SPDX"), at("Tag the image")]
        self.assertEqual(order, sorted(order))
        self.assertFalse([n for n in self.runs(found=False, built=False) if n.startswith("Tag the image")])

    def test_a_lookup_error_builds_and_never_fails_the_release(self):
        for case in ({"tree_tag": self.DENIED}, {"cosign": "[ $1 != login ]"}):
            out, _, output, summary, _ = self.identity(self.LOOKUP, **case)
            self.assertEqual((out.returncode, output), (0, ""), (case, out.stderr))
            self.assertIn("::warning::", out.stdout)
            self.assertIn("the lookup failed", summary)
        for name in (self.LOOKUP, "OnePeek/.github at this workflow's commit"):   # a hang, or no code to look up with
            self.assertIs(step_of("build-extra", name)["continue-on-error"], True)

    def test_a_promote_that_refuses_stops_the_release_with_nothing_recorded(self):
        for case in ({"cosign": "[ $1 != verify ]"}, {"label": "9" * 40}, {"release_tag": "echo sha256:" + "d" * 64}, {"release_tag": self.DENIED}):
            out, calls, output, _, _ = self.identity(self.PROMOTE, **case)
            self.assertNotEqual(out.returncode, 0, case)
            self.assertNotIn("put-parameter", calls)
            self.assertNotIn("digest=", output)
        self.assertNotIn("continue-on-error", step_of("build-extra", self.PROMOTE))   # so deploy does not start (JobGraph)

    def test_the_late_tag_is_put_on_the_built_image_and_only_warns(self):
        tag = lambda aws: run_step(step("build-extra", self.TAG), aws, {"IMAGE": "sandbox", "KEY": SANDBOX_KEY, "DIGEST": DIGEST})  # noqa: E731
        read = 'case "$*" in *imageManifestMediaType*) echo media;; *batch-get-image*) echo "{ the manifest }";; *put-image*) %s;; esac'
        out, calls, _ = tag(read % "true")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("::warning::", out.stdout)
        self.assertIn(f"put-image --repository-name onepeek-preprod/sandbox --image-tag tree-{SANDBOX_KEY} --image-manifest {{ the manifest }} "
                      f"--image-manifest-media-type media --image-digest {DIGEST}", calls)
        for aws in (read % "exit 254", "exit 254"):
            out, _, _ = tag(aws)
            self.assertEqual(out.returncode, 0)
            self.assertIn("::warning::", out.stdout)
        self.assertIs(step_of("build-extra", self.TAG)["continue-on-error"], True)


TAG_TEXT = (WORKFLOWS / "release-tag.yml").read_text(encoding="utf-8")


def next_version_block(text: str) -> list[str]:
    """The marked next-version lines, without indentation (each copy sits at its own depth)."""
    m = re.search(r"# --- next-version begin.*?\n(.*?)\n\s*# --- next-version end", text, re.S)
    assert m, "no next-version block"
    return [line.strip() for line in m.group(1).splitlines()]


def git_repo(root: Path, history: list[tuple[str, str | None]]) -> None:
    """A real git repository: one commit per (message, tag or None)."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    git = lambda *a: subprocess.run(["git", "-c", "init.defaultBranch=release", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *a],
                                    cwd=root, env=env, check=True, capture_output=True)  # fmt: skip
    git("init", "-q")
    for message, tag in history:
        git("commit", "-q", "--allow-empty", "-m", message)
        if tag:
            git("tag", tag)


class Version(unittest.TestCase):
    """REL-AUTOTAG (founder 2026-11-18): no manual bump; the version is the next one after the latest v* tag."""

    script = step("prepare", "Record the commit")
    FIRST = RELEASE["jobs"]["prepare"]["steps"]

    def version(self, history: list[tuple[str, str | None]]) -> str:
        env_first = next(s for s in self.FIRST if s.get("name", "").startswith("Record the commit"))["env"]["FIRST_VERSION"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            git_repo(root, history)
            out = subprocess.run(["bash", "-eo", "pipefail", "-c", self.script], cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL, env={
                **os.environ, **ENV, "EXTRA": "", "FIRST_VERSION": env_first, "GITHUB_OUTPUT": str(root / "output"), "GITHUB_STEP_SUMMARY": str(root / "summary"),
            })  # fmt: skip
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            output = (root / "output").read_text()
            self.assertIn(f"commit={COMMIT}", output)
            return re.search(r"^version=(.*)$", output, re.M).group(1)

    def test_a_fix_after_the_tag_is_the_next_patch(self):
        self.assertEqual(self.version([("feat: a", "v0.1.0"), ("fix: b", None), ("chore: c", None)]), "0.1.1")

    def test_a_feat_after_the_tag_is_the_next_minor(self):
        self.assertEqual(self.version([("feat: a", "v0.1.0"), ("fix: b", None), ("feat(api): c", None)]), "0.2.0")

    def test_a_breaking_change_stays_a_minor_while_major_is_0(self):
        self.assertEqual(self.version([("x", "v0.3.4"), ("fix!: b", None)]), "0.4.0")
        self.assertEqual(self.version([("x", "v0.3.4"), ("fix: b\n\nBREAKING CHANGE: gone", None)]), "0.4.0")

    def test_no_tag_starts_at_0_1_0(self):
        self.assertEqual(self.version([("feat: a", None), ("fix: b", None)]), "0.1.0")

    def test_the_latest_reachable_tag_is_used_and_the_moving_v1_tag_is_ignored(self):
        self.assertEqual(self.version([("a", "v0.1.0"), ("b", "v0.2.3"), ("fix: c", "v1")]), "0.2.4")

    def test_only_plain_x_y_z_tags_count(self):
        # RV-115 N1: a pre-release tag is neither the latest tag nor this commit's version.
        self.assertEqual(self.version([("a", "v0.2.3"), ("fix: b", "v0.2.4-rc1")]), "0.2.4")
        self.assertEqual(self.version([("a", "v0.2.3"), ("b", "v0.10.0"), ("fix: c", None)]), "0.10.1")

    def test_a_commit_already_tagged_keeps_its_version_on_a_rerun(self):
        self.assertEqual(self.version([("a", "v0.1.0"), ("feat: b", "v0.2.0")]), "0.2.0")

    def test_the_rule_is_the_same_lines_as_release_tag(self):
        self.assertEqual(next_version_block(TEXT), next_version_block(TAG_TEXT))
        self.assertEqual(TEXT.count("# --- next-version begin"), 1)

    def test_no_release_please_manifest_is_read(self):
        self.assertNotIn("release-please", TEXT)
        self.assertNotIn("VERSION_FILE", TEXT)

    def test_no_github_release_is_made_in_preprod(self):
        self.assertNotIn("gh release", TEXT)


class Tag(unittest.TestCase):
    """REL-AUTOTAG: v<version> on the released commit after a successful release only; idempotent; never moved."""

    script = step("finish", "Tag the released commit")
    SHA = "f" * 40

    def tag(self, gh: str, version: str = "0.2.0"):
        return run_step(self.script, "", {"VERSION": version, "GITHUB_SHA": self.SHA, "GITHUB_REPOSITORY": "OnePeek/backend-service"},
                        extra_stubs={"gh": gh}, with_summary=True)  # fmt: skip

    def test_a_new_tag_is_created_on_the_released_commit(self):
        out, calls, _, summary, _ = self.tag('case "$*" in *"git/ref/tags/"*) exit 1;; esac')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"gh api -X POST repos/OnePeek/backend-service/git/refs -f ref=refs/tags/v0.2.0 -f sha={self.SHA}", calls)
        self.assertIn("Tagged ffffffffffff v0.2.0.", summary)

    def test_the_tag_already_on_this_commit_is_fine(self):
        out, calls, _, summary, _ = self.tag(f'case "$*" in *"git/ref/tags/"*) echo "commit {self.SHA}";; esac')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("-X POST", calls)
        self.assertIn("already on", summary)

    def test_an_annotated_tag_on_this_commit_is_fine(self):
        gh = f'case "$*" in *"git/ref/tags/"*) echo "tag {"a" * 40}";; *"git/tags/"*) echo {self.SHA};; esac'
        out, calls, _, _, _ = self.tag(gh)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("-X POST", calls)

    def test_the_tag_on_another_commit_is_a_warning_and_is_never_moved(self):
        # RV-115: a release queued behind another computed the same version before the other's tag existed.
        out, calls, output, _, _ = self.tag(f'case "$*" in *"git/ref/tags/"*) echo "commit {"b" * 40}";; esac')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("::warning::v0.2.0 was already used by bbbbbbbbbbbb", out.stdout)
        self.assertIn("note=v0.2.0 was already used by bbbbbbbbbbbb", output)
        self.assertNotIn("-X POST", calls)
        self.assertNotIn("DELETE", calls)
        self.assertNotIn("PATCH", calls)

    def test_a_version_that_is_not_x_y_z_makes_no_tag(self):
        out, calls, _, _, _ = self.tag("exit 1", version="")
        self.assertEqual(out.returncode, 1)
        self.assertNotIn("gh ", calls)

    def test_a_failed_create_fails_the_step_with_a_note(self):
        out, _, output, _, _ = self.tag('case "$*" in *"git/ref/tags/"*) exit 1;; *POST*) exit 1;; esac')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("note=the GitHub API refused to create v0.2.0", output)

    def test_notify_gets_the_tag_outcome_and_note(self):
        env = step_of("finish", "One release notice to Slack")["env"]
        self.assertEqual(env["TAG"], "${{ steps.tag.outcome }}")
        self.assertEqual(env["TAG_NOTE"], "${{ steps.tag.outputs.note }}")
        self.assertEqual(step_of("finish", "Tag the released commit")["id"], "tag")

    def test_it_runs_after_a_clean_watch_only_and_finish_alone_holds_contents_write(self):
        # T356: the tag is a finish step (no job of its own, no runner hop); finish is the only job with contents: write.
        tag = step_of("finish", "Tag the released commit")
        for part in ("success()", "!inputs.dry-run", "steps.watch.outcome == 'success'", "steps.rollback.outcome != 'success'"):
            self.assertIn(part, tag["if"])
        self.assertNotIn("always()", tag["if"])
        self.assertNotIn("continue-on-error", tag)
        self.assertEqual(tag["env"]["VERSION"], "${{ needs.prepare.outputs.version }}")
        for name, other in RELEASE["jobs"].items():
            self.assertEqual((other.get("permissions") or {}).get("contents") == "write", name == "finish", name)
        self.assertNotIn("tag", RELEASE["jobs"])
        steps = [s.get("name", "") for s in RELEASE["jobs"]["finish"]["steps"]]
        self.assertLess(steps.index(tag["name"]), steps.index("One release notice to Slack"))

    def test_it_never_runs_after_a_failed_or_rolled_back_release(self):
        cond = step_of("finish", "Tag the released commit")["if"]

        def runs(ok=True, watch="success", rollback="skipped", dry=False):
            return step_condition(cond, ok, {"dry-run": dry}, {"watch": watch, "rollback": rollback})
        self.assertTrue(runs())
        self.assertFalse(runs(watch="failure", rollback="success"))
        self.assertFalse(runs(rollback="success"))
        self.assertFalse(runs(ok=False))
        self.assertFalse(runs(watch="skipped", dry=True))


class ArchitectureAwareTools(unittest.TestCase):
    """ci-runners.md section 5.3: tool downloads follow runner.arch, both SHA-256 values pinned; QEMU only off ARM64."""
    text = (WORKFLOWS / "release-ecs.yml").read_text(encoding="utf-8")

    def test_qemu_runs_only_off_arm64(self):
        for name in ("release-ecs.yml",):
            doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
            found = 0
            for job in doc["jobs"].values():
                for st in job.get("steps", []):
                    if "setup-qemu-action" in st.get("uses", ""):
                        found += 1
                        self.assertIn("runner.arch != 'ARM64'", st["if"], name)
            self.assertGreaterEqual(found, 1, name)


class NoRecordOnly(unittest.TestCase):
    def test_no_workflow_has_a_record_only_mode(self):
        # decision 148: db-bootstrap runs inside the release, so the record-only first release is gone.
        for path in WORKFLOWS.glob("*.yml"):
            text = path.read_text(encoding="utf-8").lower()
            for word in ("record-only", "record_only", "recordonly"):
                self.assertNotIn(word, text, path.name)
        self.assertNotIn("record-only", RELEASE[True]["workflow_call"]["inputs"])  # PyYAML reads the key `on` as True


class DbBootstrap(unittest.TestCase):
    job = RELEASE["jobs"]["db-bootstrap"]

    def test_it_calls_infras_reusable_workflow_on_release_with_the_signed_digest(self):
        self.assertEqual(self.job["uses"], "OnePeek/onepeek-infra/.github/workflows/db-bootstrap.yml@release")
        # T356: the found image's digest (prepare) or the fallback build's (build); the image's own commit as version.
        self.assertEqual(self.job["with"]["digest"], "${{ needs.prepare.outputs.digest || needs.build.outputs.digest }}")
        self.assertEqual(self.job["with"]["version"], "${{ needs.prepare.outputs.image-commit }}")
        self.assertEqual(RELEASE["jobs"]["prepare"]["outputs"]["digest"], "${{ steps.image.outputs.digest }}")
        self.assertEqual(self.job["needs"], ["prepare", "build"])
        self.assertIn("(needs.prepare.outputs.found == 'true' || needs.build.result == 'success')", self.job["if"])
        self.assertIn("!cancelled()", self.job["if"])  # build is skipped on the found-image path
        self.assertEqual(self.job["with"]["role-to-assume"], "${{ inputs.db-bootstrap-role }}")

    def test_secrets_and_permissions_are_explicit(self):
        self.assertEqual(self.job["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(self.job["secrets"], {
            "AGENTS_APP_CLIENT_ID": "${{ secrets.AGENTS_APP_CLIENT_ID }}",
            "AGENTS_APP_PRIVATE_KEY": "${{ secrets.AGENTS_APP_PRIVATE_KEY }}"})  # the App only (playbook §8a S6)

    def test_infra_read_token_is_retired(self):
        self.assertNotIn("INFRA_READ_TOKEN", RELEASE[True]["workflow_call"]["secrets"])
        self.assertEqual({n for n, j in RELEASE["jobs"].items() if "INFRA_READ_TOKEN" in str(j)}, set())

    def test_it_runs_before_migrate_and_a_failure_stops_the_release(self):
        deploy = RELEASE["jobs"]["deploy"]
        self.assertIn("db-bootstrap", deploy["needs"])
        self.assertIn("(!inputs.migrate || inputs.dry-run || needs.db-bootstrap.result == 'success')", deploy["if"])
        self.assertIn("!contains(needs.*.result, 'failure')", deploy["if"])

    def test_it_and_the_fallback_build_are_the_only_jobs_that_are_not_jobs_of_ours(self):
        # A reusable-workflow call under its own role cannot be a step, so it stays a job (foundation-reset W2.1); the
        # fallback build is the shared build-image.yml (T356 S7), pinned to a commit.
        self.assertEqual({n for n, j in RELEASE["jobs"].items() if "uses" in j}, {"db-bootstrap", "build"})
        self.assertRegex(RELEASE["jobs"]["build"]["uses"], r"^OnePeek/\.github/\.github/workflows/build-image\.yml@[0-9a-f]{40}$")

    def test_it_never_runs_in_a_dry_run(self):
        self.assertIn("!inputs.dry-run", self.job["if"])


import test_release_lock as L  # noqa: E402  (the fake S3 and ECS of the release-lock tests)


class Migrate(unittest.TestCase):
    """Row 5 with the phases of playbook §5.4a "Rollback on cancel": migrating (no ARN) before run-task, the ARN after
    it, locked once the task has stopped; a failed phase write means the key is lost and the run stops."""

    script = step("deploy", "Verify, render, register and run")

    def migrate(self, code: str = "0", held: str | None = None, **extra: str):
        held = held or L.mine()
        return L.run(self.script, keys={L.BACKEND: held}, stubs={"cosign": "if [ -p /dev/stdin ]; then cat >/dev/null; fi"}, **{
            "LOCK_TOKEN": L.TOKEN, "IMAGE_REF": "r@" + DIGEST, "SIGNING_KEY": "k", "DRY_RUN": "false", "COMMIT": COMMIT, "VERSION": "",
            "AWS_CP": '{"family": "f", "containerDefinitions": [{"name": "migrate"}]}', "AWS_REGISTER_TASK_DEFINITION": "arn:td/migrate:1",
            "AWS_RUN_TASK": L.TASK, "AWS_DESCRIBE_TASKS": code, "AWS_GET_LOG_EVENTS": "the migration line", **extra})  # fmt: skip

    def test_migrating_is_written_before_run_task_which_carries_started_by_run_id_and_attempt(self):
        out = self.migrate()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.calls.splitlines()
        run_task = next(i for i, l in enumerate(lines) if "ecs run-task" in l)
        self.assertIn("--started-by 5000-1", lines[run_task])
        first_puts = [i for i, l in enumerate(lines) if "put-object" in l][:1]  # one key per app (T211)
        self.assertTrue(first_puts and all(i < run_task for i in first_puts))
        phases = [(json.loads(p.split(" ", 1)[1])["phase"], json.loads(p.split(" ", 1)[1]).get("migrate_task")) for p in out.puts.splitlines()]
        self.assertEqual(phases, [("migrating", None), ("migrating", L.TASK), ("locked", None)])
        wait = next(i for i, l in enumerate(lines) if "tasks-stopped" in l)
        self.assertLess(wait, [i for i, l in enumerate(lines) if "put-object" in l][2])

    def test_a_lost_key_starts_no_migrate_task(self):
        out = self.migrate(held=L.record(L.REPO, L.RUN, token="e" * 32, scope="backend"))
        self.assertEqual(out.returncode, 1)
        self.assertIn("lost the release lock", out.stdout)
        self.assertNotIn("run-task", out.calls)

    def test_a_failure_prints_the_tasks_awslogs_output_after_the_task_stopped(self):
        out = self.migrate("1")
        self.assertEqual(out.returncode, 1)
        self.assertIn("the migration line", out.stdout)
        self.assertIn("--log-group-name /onepeek/preprod/one-off --log-stream-name migrate/migrate/abc123", out.calls)
        self.assertEqual(json.loads(out.keys[L.BACKEND])["phase"], "locked")   # the task has stopped: nothing to wait for

    def test_unreadable_logs_still_report_the_failure(self):
        out = self.migrate("1", FAIL_GET_LOG_EVENTS="ResourceNotFoundException")
        self.assertEqual(out.returncode, 1)
        self.assertIn("No output could be read", out.stdout)

    def test_the_login_missing_exit_is_a_plain_failure(self):
        out = self.migrate("3")
        self.assertEqual(out.returncode, 1)
        self.assertIn("db-bootstrap did not create the login", out.stdout)
        self.assertNotIn("bootstrap.yml", out.stdout)

    def test_the_text_no_longer_says_json_file(self):
        self.assertNotIn("json-file", self.script)


class PublishRules(unittest.TestCase):
    """T435, the case table of plan D3: the new image publishes its rules after migrate and before any process changes;
    after a release that did not end well the old image does it again, and the put-back runs whatever that step does."""

    NEW, OLD = (f"arn:aws:ecs:ap-south-1:111111111111:task-definition/onepeek-preprod-migrate:{n}" for n in (9, 8))
    RUNNING, STOPPED = (L.tasks((L.TASK, L.MIGRATE_TD, state)) for state in ("RUNNING", "STOPPED"))
    COMMAND = '"command":["publish-rules"]'
    ON = {"publish-rules": True, "dry-run": False}

    def rules(self, code: str = "0", **extra: str):
        return L.run(step("deploy", "Publish this release's rules"), keys={L.BACKEND: L.mine()}, **{
            "LOCK_TOKEN": L.TOKEN, "REVISION": self.NEW, "RULES_BACK": self.OLD, "DRY_RUN": "false",
            "AWS_RUN_TASK": L.TASK, "AWS_DESCRIBE_TASKS": code, "AWS_GET_LOG_EVENTS": "the rules line", **extra})  # fmt: skip

    def back(self, held: str, *describe: str, **extra: str):
        return L.run(step("finish", "The old image publishes its rules again"), keys={L.BACKEND: held}, **{
            "LOCK_TOKEN": L.TOKEN, "AWS_RUN_TASK": L.TASK, "SEQ_DESCRIBE_TASKS": json.dumps(describe or ["0"]), **extra})

    def finish(self, held: str, **extra: str):
        return L.run(L.FINISH, keys={L.BACKEND: held}, LOCK_TOKEN=L.TOKEN, GH_TOKEN="gh", **extra)

    def phases(self, out) -> list:
        records = [json.loads(line.split(" ", 1)[1]) for line in out.puts.splitlines()]
        return [(r["phase"], r.get("migrate_task") or r.get("rules_task")) for r in records]

    def put_back(self, held: str):
        """The put-back of the services right after, from the record the rules step left."""
        out = self.finish(held, AWS_DESCRIBE_TASKS=self.STOPPED)
        for svc, td in L.PREV.items():
            self.assertIn(f"--service {svc} --task-definition {td}", out.calls)
        return out

    def test_a_normal_release_publishes_with_the_new_revision_under_the_lock(self):
        out = self.rules()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        run_task = next(line for line in out.calls.splitlines() if "run-task" in line)
        self.assertIn(f"--task-definition {self.NEW} ", run_task)
        self.assertIn(self.COMMAND, run_task)
        self.assertEqual(self.phases(out), [("locked", None), ("migrating", None), ("migrating", L.TASK), ("locked", None)])
        self.assertEqual(json.loads(out.keys[L.BACKEND])["rules_back"], self.OLD)

    def test_it_runs_after_migrate_and_before_any_process_changes(self):
        ids = [s.get("id") for s in RELEASE["jobs"]["deploy"]["steps"]]
        self.assertEqual(ids.index("rules"), ids.index("migrate") + 2)   # between them only its role session
        self.assertLess(ids.index("rules"), ids.index("previous"))
        self.assertNotIn("if", step_of("deploy", "Record every service's"))   # so a failed rules step stops it

    def test_a_failed_rules_step_stops_the_release_and_the_old_image_publishes_again(self):
        for code in ("1", "2", "3", "78", "None"):
            out = self.rules(code)
            self.assertEqual(out.returncode, 1, code)
            self.assertIn("No process was changed", out.stdout)
            self.assertIn("the rules line", out.stdout)
            again = self.back(out.keys[L.BACKEND])
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertIn(f"--task-definition {self.OLD} ", again.calls)
            self.assertIn(self.COMMAND, again.calls)
            self.assertEqual(self.finish(again.keys[L.BACKEND]).keys, {})

    def test_a_hanging_rules_step_stops_the_release_and_keeps_the_key_while_it_runs(self):
        out = self.rules(FAIL_WAIT="Max attempts exceeded")   # as when the step limit kills it: nothing after the wait runs
        self.assertEqual(out.returncode, 1)
        self.assertEqual(self.phases(out)[-1], ("migrating", L.TASK))
        # It has stopped by the time finish runs; then one that never stops: the old rules go out, the key stays.
        ended = self.back(out.keys[L.BACKEND], self.STOPPED, "0")
        self.assertIn(f"--task-definition {self.OLD} ", ended.calls)
        self.assertEqual(self.finish(ended.keys[L.BACKEND]).keys, {})
        hung = self.back(out.keys[L.BACKEND], self.RUNNING, self.RUNNING, self.RUNNING, self.RUNNING, self.RUNNING, LOCK_MIGRATE_WAIT_SECONDS="0")
        self.assertIn("::warning::", hung.stdout)
        self.assertIn(f"--task-definition {self.OLD} ", hung.calls)
        kept = self.finish(hung.keys[L.BACKEND], AWS_DESCRIBE_TASKS=self.RUNNING)
        self.assertEqual(kept.returncode, 1)
        record = json.loads(kept.keys[L.BACKEND])
        self.assertEqual((record["phase"], record["migrate_task"]), ("migrating", L.TASK))

    def test_this_releases_image_without_the_command_stops_the_release(self):
        out = self.rules("2")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("::error::This release's image does not know publish-rules", out.stdout)
        self.assertNotIn("::notice::", out.stdout)

    def test_an_old_image_without_the_command_is_a_notice_in_either_phase(self):
        for held in (L.mine("migrating", rules_back=self.OLD), L.mine("rolling", previous=L.PREV, rules_back=self.OLD)):
            out = self.back(held, "2")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("::notice::", out.stdout)
            self.assertIn(f"--task-definition {self.OLD} ", out.calls)

    def test_after_a_failed_roll_smoke_or_alarm_the_old_image_publishes_and_the_record_stays_rolling(self):
        held = L.mine("rolling", previous=L.PREV, rules_back=self.OLD)
        for code in ("0", "2"):   # 2: the first release with the command, whose old image does not know it
            out = self.back(held, code)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn(f"--task-definition {self.OLD} ", out.calls)
            self.assertEqual(self.phases(out), [("rolling", None), ("rolling", L.TASK), ("rolling", None)])
            self.assertEqual(self.put_back(out.keys[L.BACKEND]).keys, {})

    def test_the_services_go_back_whatever_the_old_rules_step_does(self):
        held = L.mine("rolling", previous=L.PREV, rules_back=self.OLD)
        bad = [{"AWS_DESCRIBE_TASKS": code} for code in ("1", "3", "78", "None")]
        for fail in [*bad, {"FAIL_RUN_TASK": "AccessDenied"}, {"FAIL_WAIT": "Max attempts exceeded"}, {"FAIL_GET_OBJECT": "AccessDenied"}]:
            out = self.back(held, SEQ_DESCRIBE_TASKS="", **fail)
            self.assertEqual(out.returncode, 1, fail)
            self.assertIn("::error::The old rules are not published again", out.stdout)
            self.assertEqual(self.put_back(out.keys[L.BACKEND]).returncode, 0, fail)
        steps = {s.get("id"): s for s in RELEASE["jobs"]["finish"]["steps"]}
        self.assertNotIn("rules", steps["rollback"]["if"] + steps["unlock"]["if"])
        self.assertNotIn("success()", steps["rollback"]["if"] + steps["unlock"]["if"])

    def test_a_hanging_old_rules_task_keeps_the_key_after_the_put_back(self):
        held = L.mine("rolling", previous=L.PREV, rules_back=self.OLD)
        left = self.back(held, FAIL_WAIT="Max attempts exceeded").keys[L.BACKEND]
        after_rollback = json.dumps({k: v for k, v in json.loads(left).items() if k != "previous"} | {"phase": "locked"})
        for record in (left, after_rollback):   # put back by finish's unlock (a cancelled run), or by its rollback step
            out = self.finish(record, AWS_DESCRIBE_TASKS=self.RUNNING)
            self.assertEqual(out.returncode, 1)
            self.assertEqual(self.phases(out)[-1], ("migrating", L.TASK))
            self.assertEqual("update-service" in out.calls, record == left)

    def test_a_release_cancelled_right_after_the_rules_step_started_publishes_the_old_rules(self):
        # Cancelled between run-task and the ARN's write: the task is found by its started-by.
        held = L.mine("migrating", rules_back=self.OLD)
        out = self.back(held, self.STOPPED, "0", AWS_LIST_TASKS=L.TASK)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"--task-definition {self.OLD} ", out.calls)

    def test_nothing_is_published_when_the_rules_step_never_started_or_the_key_is_lost(self):
        lost = L.record(L.REPO, L.RUN, token="e" * 32, scope="backend", rules_back=self.OLD)
        for held in (L.mine(), L.mine("migrating", migrate_task=L.TASK), lost):
            out = self.back(held)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertNotIn("run-task", out.calls)

    def test_the_old_rules_step_runs_exactly_when_the_release_did_not_end_well(self):
        role, back = (step_of("finish", n)["if"] for n in ("A fresh role session for the old rules", "The old image publishes"))
        self.assertEqual(role, back)

        def runs(watch="skipped", cancelled=False, deploy="failure", guard="success", **inputs):
            expr = back.replace("cancelled()", repr(cancelled)).replace("needs.deploy.result", repr(deploy))
            return step_condition(expr, False, {**self.ON, **inputs}, {"guard": guard, "watch": watch})
        for case in ({}, {"watch": "failure"}, {"deploy": "cancelled", "cancelled": True}, {"watch": "success", "cancelled": True}):
            self.assertTrue(runs(**case), case)
        for case in ({"watch": "success"}, {"deploy": "skipped"}, {"guard": "failure"}, {"publish-rules": False}, {"dry-run": True}):
            self.assertFalse(runs(**case), case)

    def migrate(self, **extra: str):
        return Migrate().migrate(**{"PUBLISH_RULES": "true", "AWS_REGISTER_TASK_DEFINITION": "", "AWS_DESCRIBE_SERVICES": L.PREV["worker"],
                                    "AWS_CP": '{"family": "onepeek-preprod-migrate", "containerDefinitions": [{"name": "migrate"}]}',
                                    "AWS_DESCRIBE_TASK_DEFINITION": "r@old\tsha-" + "2" * 12, **extra})

    def test_migrate_registers_the_old_image_first_and_its_own_revision_last(self):
        out = self.migrate()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        family = "arn:aws:ecs:ap-south-1:111111111111:task-definition/onepeek-preprod-migrate:"
        self.assertEqual(out.output.splitlines(), [f"rules-back={family}100", f"revision={family}101"])
        first = self.migrate(AWS_DESCRIBE_SERVICES="None")   # no worker before this release
        self.assertEqual(first.output.splitlines(), [f"revision={family}100"])

    def test_the_old_revision_holds_the_live_workers_image_and_commit(self):
        script = Migrate.script + "\ncat migrate-old.json\n"
        with unittest.mock.patch.object(Migrate, "script", script):
            old = json.loads(self.migrate().stdout.splitlines()[-1])
        self.assertEqual(old["containerDefinitions"][0]["image"], "r@old")
        self.assertIn({"key": "commit", "value": "sha-" + "2" * 12}, old["tags"])

    def test_off_by_default_nothing_differs(self):
        self.assertIs(yaml.safe_load(TEXT)[True]["workflow_call"]["inputs"]["publish-rules"]["default"], False)
        out = self.migrate(PUBLISH_RULES="false")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.calls.count("register-task-definition"), 1)
        self.assertNotIn("--services worker", out.calls)
        for job in ("prepare", "deploy", "finish"):
            for st in RELEASE["jobs"][job]["steps"]:
                if re.search(r"rules", st.get("name", "")):
                    self.assertIn("inputs.publish-rules", st["if"], st["name"])

    def test_a_dry_run_says_what_would_run_and_runs_nothing(self):
        out = self.rules(DRY_RUN="true")
        self.assertEqual((out.returncode, out.calls), (0, ""))
        self.assertIn("publish-rules", out.stdout)

    def test_it_is_refused_without_migrate(self):
        st = step_of("prepare", "publish-rules needs migrate")
        self.assertTrue(step_condition(st["if"], True, {"publish-rules": True, "migrate": False}, {}))
        self.assertFalse(step_condition(st["if"], True, {"publish-rules": True, "migrate": True}, {}))
        self.assertEqual(run_step(st["run"], "")[0].returncode, 1)


class OpenCheck(unittest.TestCase):
    """T435: with open-check the release asks `app-run switch release-check` (backend LLD 2 Access, 3.8) before the first
    roll, and again once the new worker has replaced the old one; only the exit code answers."""

    FIRST, ROLL = "Would a process that starts now open?", "Verify, render, register and update each order"
    ORDERS = "open-check needs worker alone"
    REVISION = "arn:aws:ecs:ap-south-1:111111111111:task-definition/onepeek-preprod-worker:7"
    ONCE = '"command":["switch","release-check"]'
    WAITING = '"command":["switch","release-check","--wait-seconds","180"]'
    FUNCTION = step("deploy", FIRST).split("<<'SH'\n", 1)[1].split("\nSH\n", 1)[0] + "\n"
    STOPS = {"1": "could not answer (exit code 1)", "2": "could not answer (exit code 2)", "3": "no (exit code 3)",
             "5": "could not answer (exit code 5)", "6": "in time (exit code 6)", "78": "could not answer (exit code 78)",
             "None": "gave no exit code", "": "gave no exit code"}  # fmt: skip

    def first(self, code: str = "0", **extra: str):
        return L.run(step("deploy", self.FIRST), **{
            "REVISION": self.REVISION, "SERVICES": '["pgbouncer", "worker", "api"]', "ALLOW_CLOSED": "false", "DRY_RUN": "false",
            "AWS_RUN_TASK": L.TASK, "AWS_DESCRIBE_TASKS": code, **extra})  # fmt: skip

    def roll(self, code: str = "0", task: str = "echo arn:task/t1", wait: str = "exit 0", **extra: str):
        """Every order becomes stable at once; returns the result and the updates and one-offs in the order they came."""
        aws = f"""case "$*" in
*"s3 cp"*) echo '{{"family": "f", "containerDefinitions": [{{"name": "c"}}]}}';;
*register-task-definition*) echo arn:td/f:1;;
*run-task*) {task};;
*tasks-stopped*) {wait};;
*describe-tasks*) echo "{code}";;
""" + DESCRIBE + """
esac"""
        out, calls, _ = run_step(step("deploy", self.ROLL), aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "GITHUB_RUN_ATTEMPT": "1",
            "ORDERS": '[["pgbouncer"], ["worker"], ["api", "scheduler"]]', "OPEN_CHECK": "true", "ALLOW_CLOSED": "false", **extra},
            files={"ds.py": DESCRIBE_PY, "open-check.sh": self.FUNCTION})  # fmt: skip
        seen = ["check" if " run-task " in line else line.split("--service ", 1)[1].split()[0]
                for line in calls.splitlines() if " run-task " in line or " update-service " in line]
        return out, seen, calls

    def test_open_goes_on_both_times(self):
        out = self.first()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        run_task = next(line for line in out.calls.splitlines() if "run-task" in line)
        self.assertIn(f"--task-definition {self.REVISION} ", run_task)
        self.assertIn(self.ONCE, run_task)
        self.assertIn("containers[?name=='worker'].exitCode", out.calls)   # a sidecar's code is no answer
        out, seen, calls = self.roll()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(seen, ["pgbouncer", "worker", "check", "api", "scheduler"])
        self.assertIn(self.WAITING, calls)
        self.assertIn("--task-definition arn:td/f:1 ", next(line for line in calls.splitlines() if "run-task" in line))

    def test_the_second_question_comes_after_worker_is_stable(self):
        _, _, calls = self.roll()
        lines = calls.splitlines()
        poll = max(i for i, line in enumerate(lines) if "--services worker --output json" in line)
        self.assertLess(poll, next(i for i, line in enumerate(lines) if "run-task" in line))
        _, seen, _ = self.roll(ROLLOUT='[[["PRIMARY", "f:1", "FAILED", 0, 1]]]', ORDERS='[["worker"], ["api"]]')
        self.assertEqual(seen, ["worker"])   # a worker that did not become stable is not asked about

    def test_worker_in_the_last_order_is_asked_about_too(self):
        out, seen, _ = self.roll("3", ORDERS='[["pgbouncer"], ["worker"]]')
        self.assertEqual((out.returncode, seen), (1, ["pgbouncer", "worker", "check"]))

    def test_every_other_answer_stops_the_release_both_times(self):
        for allow in ("false", "true"):   # the second input lets only a closed switch pass
            for code, words in self.STOPS.items():
                out = self.first(code, ALLOW_CLOSED=allow)
                self.assertEqual(out.returncode, 1, (code, allow))
                self.assertIn(words, out.stdout)
                self.assertIn("No process was changed", out.stdout)
                self.assertNotIn("update-service", out.calls)
                out, seen, _ = self.roll(code, ALLOW_CLOSED=allow)
                self.assertEqual((out.returncode, seen), (1, ["pgbouncer", "worker", "check"]), (code, allow))
                self.assertIn(words, out.stdout)
                self.assertIn("Every service is put back", out.stdout)

    def test_closed_by_the_switch_goes_on_only_where_the_second_input_allows_it(self):
        out = self.first("4")
        self.assertEqual(out.returncode, 1)
        self.assertIn("closed by the switch (exit code 4)", out.stdout)
        out, seen, _ = self.roll("4")
        self.assertEqual((out.returncode, seen), (1, ["pgbouncer", "worker", "check"]))
        out = self.first("4", ALLOW_CLOSED="true")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("::notice::", out.stdout)
        out, seen, _ = self.roll("4", ALLOW_CLOSED="true")
        self.assertEqual((out.returncode, seen), (0, ["pgbouncer", "worker", "check", "api", "scheduler"]), out.stdout + out.stderr)

    def test_a_task_that_never_started_or_never_stopped_stops_the_release(self):
        for fail in ({"FAIL_RUN_TASK": "AccessDenied"}, {"AWS_RUN_TASK": "None"}, {"FAIL_WAIT": "Max attempts exceeded"},
                     {"FAIL_DESCRIBE_TASKS": "ThrottlingException"}):
            self.assertEqual(self.first(**fail).returncode, 1, fail)
        for fail in ({"task": "exit 254"}, {"task": "echo None"}, {"wait": "exit 255"}):
            out, seen, _ = self.roll(**fail)
            self.assertEqual((out.returncode, seen), (1, ["pgbouncer", "worker", "check"]), fail)

    def test_the_log_is_never_the_answer(self):
        self.assertNotIn("aws logs", self.FUNCTION)
        self.assertEqual(self.first("3", AWS_GET_LOG_EVENTS='{"outcome": "done"}').returncode, 1)

    def test_a_stop_before_the_first_roll_puts_nothing_back_and_a_later_one_everything(self):
        steps = RELEASE["jobs"]["deploy"]["steps"]
        ids = [s.get("id") for s in steps]
        self.assertLess(ids.index("rules"), ids.index("open"))
        self.assertLess(ids.index("index"), ids.index("open"))
        routes = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("The gateway routes"))
        self.assertLess(ids.index("open"), routes)
        self.assertLess(routes, ids.index("previous"))
        self.assertNotIn("if", steps[ids.index("previous")])   # so a failed check stops it
        self.assertNotIn("continue-on-error", steps[ids.index("open")])
        verify = RELEASE["jobs"]["finish"]["env"]["VERIFY_RUNS"].replace("needs.deploy.result", "'failure'")
        for previous, runs in (("", False), ('{"worker": "td:1"}', True)):
            self.assertEqual(step_condition(verify, False, {"dry-run": False}, {}, {"previous": previous}), runs)

    def test_the_put_back_does_not_ask_about_the_check(self):
        for s in RELEASE["jobs"]["finish"]["steps"]:
            self.assertNotIn("open-check", json.dumps(s), s.get("name"))
            self.assertNotIn("open_check", json.dumps(s), s.get("name"))

    def test_a_release_that_does_not_roll_worker_is_refused(self):
        out = self.first(SERVICES='["api", "worker-two"]')
        self.assertEqual((out.returncode, out.calls), (1, ""))

    def migrate(self, on: str):
        return Migrate().migrate(OPEN_CHECK=on, AWS_REGISTER_TASK_DEFINITION="",
                                 AWS_CP='{"family": "onepeek-preprod-worker", "containerDefinitions": [{"name": "worker"}]}')

    def test_the_new_image_is_asked_not_the_live_one(self):
        out = self.migrate("true")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("/taskdef/worker.json", out.calls)
        self.assertEqual([line.split("=")[0] for line in out.output.splitlines()], ["open-check", "revision"])
        self.assertEqual(step_of("deploy", self.FIRST)["env"]["REVISION"], "${{ steps.migrate.outputs.open-check }}")

    def test_off_by_default_nothing_differs(self):
        declared = yaml.safe_load(TEXT)[True]["workflow_call"]["inputs"]
        for name in ("open-check", "open-check-allow-closed"):
            self.assertIs(declared[name]["default"], False)
        self.assertEqual(step_of("deploy", self.FIRST)["if"], "${{ inputs.open-check }}")
        out = self.migrate("false")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("/taskdef/worker.json", out.calls)
        self.assertEqual(out.calls.count("register-task-definition"), 1)
        out, seen, _ = self.roll("3", OPEN_CHECK="false")
        self.assertEqual((out.returncode, seen), (0, ["pgbouncer", "worker", "api", "scheduler"]), out.stdout + out.stderr)

    def test_a_dry_run_says_what_would_run_and_runs_nothing(self):
        out = self.first(DRY_RUN="true")
        self.assertEqual((out.returncode, out.calls), (0, ""))
        self.assertIn("release-check", out.stdout)

    def orders(self, index: dict | None = None, aws: str = "", **orders: int):
        """INDEX with these orders, as infra publishes it, through the refusal in prepare."""
        index = {f: {**e, "order": orders.get(e["service"], e["order"])} for f, e in INDEX.items()} if index is None else index
        stub = aws or f"""case "$*" in *"taskdef/index.json"*) echo '{json.dumps(index)}' > index.json;; esac"""
        return run_step(step("prepare", self.ORDERS), stub)[0]

    def test_worker_alone_and_first_passes_with_the_daemons_at_0_before_it(self):
        out = self.orders(worker=1, api=2)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_worker_beside_or_behind_another_service_is_refused_by_name(self):
        # The first case is infra's rollout_orders = {}: every service at order 1.
        for orders, named in (({}, "api"), ({"worker": 2}, "api"), ({"worker": 0, "api": 2}, "pgbouncer, valkey"),
                              ({"worker": 2, "api": 3, "valkey": 1}, "valkey")):
            out = self.orders(**orders)
            self.assertEqual(out.returncode, 1, orders)
            self.assertRegex(out.stderr, rf"::error::open-check: rolled with or before worker \(order \d\): {named}; infra's rollout_orders .* must be live first")

    def test_an_index_without_worker_or_unreadable_is_refused(self):
        out = self.orders(index={})
        self.assertEqual(out.returncode, 1)
        self.assertIn("names no worker service", out.stderr)
        self.assertNotEqual(self.orders(aws="exit 254").returncode, 0)

    def test_the_orders_are_checked_in_prepare_only_with_open_check(self):
        st = step_of("prepare", self.ORDERS)
        for on, skip, runs in ((True, "false", True), (False, "false", False), (True, "true", False)):
            expr = st["if"].replace("steps.order.outputs.skip", repr(skip))
            self.assertEqual(step_condition(expr, True, {"open-check": on}, {}), runs, (on, skip))

    def test_it_is_refused_for_another_image_without_migrate_or_with_assets(self):
        st = step_of("prepare", "open-check is only for the backend image")
        good = {"open-check": True, "image": "backend", "migrate": True, "assets": False}
        for change, refused in (({}, False), ({"image": "web"}, True), ({"migrate": False}, True), ({"assets": True}, True),
                                ({"open-check": False, "image": "web", "migrate": False, "assets": True}, False)):
            self.assertEqual(step_condition(st["if"], True, {**good, **change}, {}), refused, change)
        self.assertEqual(run_step(st["run"], "")[0].returncode, 1)


class EventRoutesStep(unittest.TestCase):
    """T435: with event-routes, prepare refuses a backend release whose live event routes are missing, before the build,
    db-bootstrap and migrate. The check itself is scripts/test_event_routes.py's."""

    NAME = "Event routes."
    # python3 -m venv <dir>: a pip and a python that note their arguments; the python exits with $ROUTES.
    VENV = """mkdir -p "$3/bin"
printf '#!/bin/bash\\nexit %s\\n' "${PIP:-0}" > "$3/bin/pip"
printf '#!/bin/bash\\necho "routes $*"\\nexit %s\\n' "${ROUTES:-0}" > "$3/bin/python"
chmod +x "$3"/bin/*"""

    def check(self, image: str = "backend", **env: str):
        script = step("prepare", self.NAME)
        with tempfile.TemporaryDirectory() as d:
            out, _, _ = run_step(script, "", {"IMAGE": image, "RUNNER_TEMP": d, **env}, extra_stubs={"python3": self.VENV})
        return out

    def test_it_runs_only_with_the_input_and_never_on_a_skip(self):
        st = step_of("prepare", self.NAME)
        cases = ((True, "false", True), (True, "true", False), (False, "false", False), (False, "true", False))
        for on, skip, runs in cases:
            for dry_run in (True, False):   # it only reads, so a dry run checks too
                expr = st["if"].replace("steps.order.outputs.skip", repr(skip))
                self.assertEqual(step_condition(expr, True, {"event-routes": on, "dry-run": dry_run}, {}), runs, (on, skip, dry_run))
        declared = RELEASE[True]["workflow_call"]["inputs"]["event-routes"]
        self.assertEqual((declared["type"], declared["default"]), ("boolean", False))

    def test_it_comes_after_the_order_check_and_before_the_build_db_bootstrap_and_migrate(self):
        steps = RELEASE["jobs"]["prepare"]["steps"]
        names = [s.get("name", "") for s in steps]
        at = next(i for i, n in enumerate(names) if n.startswith(self.NAME))
        self.assertTrue(names[at - 2].startswith("Order."), names[at - 2])
        fetch = steps[at - 1]   # after the caller's checkout, which empties the workspace
        self.assertIn("scripts/event_routes.py", fetch["with"]["sparse-checkout"])
        self.assertIn("scripts/image_identity.py", fetch["with"]["sparse-checkout"])
        self.assertEqual((fetch["with"]["path"], fetch["with"]["ref"]), ("_gh", "${{ job.workflow_sha }}"))
        self.assertLess(at, next(i for i, n in enumerate(names) if n.startswith("The tested image of this tree")))
        self.assertNotIn("continue-on-error", steps[at])
        for job in ("build", "build-extra", "db-bootstrap", "deploy"):
            self.assertIn("prepare", needs_of(job), job)

    def test_it_passes_on_the_answer_of_the_check(self):
        for code in ("0", "1"):
            self.assertEqual(self.check(ROUTES=code).returncode, int(code))

    def test_it_is_refused_for_any_other_image(self):
        out = self.check("web")
        self.assertEqual(out.returncode, 1)
        self.assertIn("only for the backend image", out.stdout)

    def test_a_failed_install_could_not_be_checked(self):
        out = self.check(PIP="1")
        self.assertEqual(out.returncode, 1)
        self.assertIn("could not be checked", out.stdout)

    def test_the_command_names_the_environment_and_this_commits_needs_file(self):
        self.assertIn('_gh/scripts/event_routes.py --name "${NAME}" --environment "${ENVIRONMENT}" --region "${AWS_REGION}" --needs contract/needs.json',
                      step("prepare", self.NAME))


class Rolling(unittest.TestCase):
    """deploy writes rolling with previous and previous_lambda before the first update-service; verify writes done or
    locked (playbook §5.4a "Rollback on cancel")."""

    script = step("deploy", "Record every service's current task definition")

    def previous(self, held: str | None = None, **extra: str):
        held = held or L.mine()
        return L.run(self.script, keys={L.BACKEND: held}, **{
            "LOCK_TOKEN": L.TOKEN, "SERVICES": '["api", "worker"]', "HAS_SANDBOX": "yes", "DRY_RUN": "false",
            "AWS_DESCRIBE_SERVICES": L.PREV["api"], "AWS_GET_ALIAS": "2", "AWS_LIST_VERSIONS_BY_FUNCTION": "$LATEST 1 2 3",
            **extra})  # fmt: skip

    def test_rolling_is_written_with_previous_and_previous_lambda_and_then_the_output(self):
        out = self.previous()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        rec = json.loads(out.keys[L.BACKEND])
        self.assertEqual(rec["phase"], "rolling")
        self.assertEqual(rec["previous"], {"api": L.PREV["api"], "worker": L.PREV["api"]})
        # T91: the functions the caller names (sandbox-functions, default parse; Fetch is not built), each at the version
        # its live alias points to (2), not the newest published one (3, a rolled-back release's failed version).
        self.assertEqual(rec["previous_lambda"], {"onepeek-preprod-sandbox-parse": "2"})
        both = json.loads(self.previous(SANDBOX_FUNCTIONS="parse fetch").keys[L.BACKEND])["previous_lambda"]
        self.assertEqual(both, {"onepeek-preprod-sandbox-parse": "2", "onepeek-preprod-sandbox-fetch": "2"})
        self.assertIn('previous={"api": ', out.output)
        self.assertIn('previous_lambda={"onepeek-preprod-sandbox-parse": "2"}', out.output)

    def test_a_lost_key_writes_no_previous_so_verify_never_rolls_back(self):
        out = self.previous(held=L.record(L.REPO, L.RUN, token="e" * 32, scope="backend"))
        self.assertEqual(out.returncode, 1)
        self.assertNotIn("previous=", out.output)

    def test_a_dry_run_writes_no_phase(self):
        out = self.previous(DRY_RUN="true")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.puts, "")

    def test_it_comes_before_the_first_update_service(self):
        names = [s.get("name", "") for s in RELEASE["jobs"]["deploy"]["steps"]]
        rec = names.index(next(n for n in names if n.startswith("Record every service's current task definition")))
        roll = names.index(next(n for n in names if n.startswith("Verify, render, register and update each order")))
        self.assertLess(rec, roll)

    def test_verify_writes_done_after_a_clean_watch_and_locked_after_a_stable_rollback(self):
        end = step("finish", "Record the end in the release lock")
        phase_of = step_of("finish", "Record the end in the release lock")["with"]["phase"]
        for watch, phase in (("success", "done"), ("failure", "locked")):
            held = L.mine("rolling", previous=L.PREV)
            out = L.run(end, keys={L.BACKEND: held}, LOCK_TOKEN=L.TOKEN, PHASE=step_value(phase_of, True, {}, {"watch": watch}))
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            rec = json.loads(out.keys[L.BACKEND])
            self.assertEqual(rec["phase"], phase)
            self.assertNotIn("previous", rec)
        st = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("name", "").startswith("Record the end"))
        self.assertEqual(st["if"], "${{ !cancelled() && env.VERIFY_RUNS == 'true' && steps.guard.outcome == 'success' && "
                                   "steps.creds.outcome == 'success' && (steps.watch.outcome == 'success' || steps.rollback.outcome == 'success') }}")


class DeployBucketWrites(unittest.TestCase):
    def test_writes_send_no_encryption_header_so_the_bucket_default_applies(self):
        # `--sse aws:kms` with no key ID makes S3 use the AWS-managed key, not the bucket default; a key ID is the alias form the policy denies.
        for name in ("release-ecs.yml", "operate.yml"):
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
            self.assertFalse([line for line in code if "--sse" in line], name)


FUNCTION = re.search(r"# --- render-taskdef begin[^\n]*\n(.*?)# --- render-taskdef end ---", step("deploy", "Verify, render, register and run"), re.S).group(1)
REF = "r@" + DIGEST


def render(template: dict, image_ref: str = REF, commit: str = COMMIT, version: str = "", mode: str = "one-off",
           current: dict | None = None, allow_drop: str = ""):
    with tempfile.TemporaryDirectory() as d:
        Path(d, "t.json").write_text(json.dumps(template))
        if current is not None:
            Path(d, "current.json").write_text(json.dumps(current))
            mode = str(Path(d, "current.json"))
        stub = Path(d, "aws")
        stub.write_text(f"#!/bin/bash\ncat '{d}/t.json'\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        return subprocess.run(["bash", "-c", FUNCTION + f"\nrender api '{mode}'"], capture_output=True, text=True, env={
            **os.environ, "PATH": f"{d}:{os.environ['PATH']}", "NAME": "n", "IMAGE_REF": image_ref, "COMMIT": commit, "VERSION": version, "GITHUB_RUN_ID": "9",
            "ALLOW_DROP": allow_drop,
        })  # fmt: skip


SIDECAR = {"name": "pgbouncer-agent", "entryPoint": ["app-run", "pgbouncer-agent"], "environment": [{"name": "ONEPEEK_SERVICE", "value": "pgbouncer"}]}
MAIN = {"name": "pgbouncer", "image": "111.dkr.ecr/onepeek-preprod/pgbouncer@sha256:" + "e" * 64, "command": ["pgbouncer", "/etc/p.ini"]}


class RenderFunction(unittest.TestCase):
    def test_the_only_container_gets_the_image(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api"}]})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["containerDefinitions"][0]["image"], REF)

    def test_a_two_container_template_fills_only_the_sidecar(self):
        out = render({"family": "f", "containerDefinitions": [MAIN, SIDECAR]})
        self.assertEqual(out.returncode, 0, out.stderr)
        main, sidecar = json.loads(out.stdout)["containerDefinitions"]
        self.assertEqual(main["image"], MAIN["image"])
        self.assertEqual(sidecar["image"], REF)

    def test_nothing_else_changes_so_iam_sec_5_and_6_still_hold(self):
        # IAM-SEC-5 (environment block) and IAM-SEC-6 (fixed entryPoint, no command) are checked on the template;
        # rendering adds only the image and the tags.
        template = {"family": "f", "taskRoleArn": "arn:role/pgbouncer", "containerDefinitions": [MAIN, SIDECAR]}
        doc = json.loads(render(template).stdout)
        for before, after in zip(template["containerDefinitions"], doc["containerDefinitions"]):
            self.assertEqual({k: v for k, v in after.items() if k != "image"}, {k: v for k, v in before.items() if k != "image"})
        self.assertNotIn("command", doc["containerDefinitions"][1])
        self.assertEqual(doc["taskRoleArn"], "arn:role/pgbouncer")
        self.assertEqual(doc["tags"], [{"key": "commit", "value": COMMIT}, {"key": "release-run", "value": "9"}])

    def test_tags_are_the_commit_and_run_and_a_version_only_when_promoting(self):
        tags = json.loads(render({"family": "f", "containerDefinitions": [{"name": "api"}]}, version="v1.2.3").stdout)["tags"]
        self.assertEqual(tags, [{"key": "commit", "value": COMMIT}, {"key": "release-run", "value": "9"}, {"key": "version", "value": "v1.2.3"}])

    def test_no_commit_refuses(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api"}]}, commit="")
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(out.stdout, "")

    def test_release_steps_never_pass_a_version_tag_in_preprod(self):
        deploy = RELEASE["jobs"]["deploy"]
        renders = [st for st in deploy["steps"] if "render-taskdef begin" in st.get("run", "")]
        self.assertEqual(len(renders), 3)  # migrate, the rollout, ops
        for st in renders:
            self.assertEqual(st["env"]["VERSION"], "", st["name"])
            self.assertNotIn("COMMIT", st["env"], st["name"])  # the job's, the one the build recorded
            self.assertNotIn("IMAGE_REF", st["env"], st["name"])
        # T356: COMMIT is the release commit; IMAGE_COMMIT (the commit the image was built from) is for the promote
        # check and the web-assets folder only; the image is the found one (prepare) or the fallback build's.
        self.assertEqual(deploy["env"]["COMMIT"], "${{ needs.prepare.outputs.commit }}")
        self.assertEqual(deploy["env"]["IMAGE_COMMIT"], "${{ needs.prepare.outputs.image-commit }}")
        self.assertEqual(deploy["env"]["IMAGE_REF"], "${{ needs.prepare.outputs.image-ref || needs.build.outputs.image-ref }}")
        self.assertIn("inputs.image, needs.prepare.outputs.digest || needs.build.outputs.digest, needs.build-extra.outputs.sandbox", deploy["env"]["DIGESTS"])  # its JSON: BuildExtra
        users = [st.get("name") or st.get("uses") for st in deploy["steps"] if "IMAGE_COMMIT" in str(st.get("run", ""))]
        self.assertEqual(len(users), 2, users)
        self.assertTrue(users[0].startswith("Promote the image") and users[1].startswith("Copy /app/dist/assets"), users)

    def test_a_null_empty_or_missing_image_is_filled(self):
        for container in ({"name": "api", "image": None}, {"name": "api", "image": ""}, {"name": "api"}):
            out = render({"family": "f", "containerDefinitions": [container]})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["containerDefinitions"][0]["image"], REF)

    def test_a_blank_or_non_string_image_refuses(self):
        for image in ("   ", 5, ["x"]):
            out = render({"family": "f", "containerDefinitions": [{**MAIN, "image": image}, SIDECAR]})
            self.assertNotEqual(out.returncode, 0, image)
            self.assertIn("pgbouncer", out.stderr)
            self.assertEqual(out.stdout, "")

    def test_an_empty_release_image_refuses(self):
        self.assertNotEqual(render({"family": "f", "containerDefinitions": [{"name": "api"}]}, image_ref="").returncode, 0)

    def test_a_placeholder_left_refuses(self):
        self.assertNotEqual(render({"family": "f", "containerDefinitions": [{"name": "api", "x": "__IMAGE__"}]}).returncode, 0)


def env(*names):
    return [{"name": n, "value": "x"} for n in names]


def secrets(*names):
    return [{"name": n, "valueFrom": "arn:ssm:" + n} for n in names]


RUNNING = {"family": "f", "containerDefinitions": [{"name": "api", "image": "old", "environment": env("A", "B"), "secrets": secrets("S")}]}


class DropProtection(unittest.TestCase):
    """delivery-pipelines §5 step 4: per service, against the service's currently registered task definition."""

    def test_a_setting_or_secret_that_would_disappear_is_refused(self):
        for c in ({"name": "api", "environment": env("A"), "secrets": secrets("S")}, {"name": "api", "environment": env("A", "B")}):
            out = render({"family": "f", "containerDefinitions": [c]}, current=RUNNING)
            self.assertNotEqual(out.returncode, 0, c)
            self.assertIn("drop protection", out.stderr)
            self.assertEqual(out.stdout, "")

    def test_a_dropped_name_listed_in_allow_drop_passes(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A")}]}, current=RUNNING, allow_drop="B, S")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("B", out.stderr)

    def test_allow_drop_allows_only_the_names_it_lists(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A")}]}, current=RUNNING, allow_drop="B")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("api/S", out.stderr)

    def test_a_name_moved_between_settings_and_secrets_is_not_a_drop(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A", "S"), "secrets": secrets("B")}]}, current=RUNNING)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_name_in_both_settings_and_secrets_is_refused_even_on_a_first_deploy(self):
        both = {"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A", "S"), "secrets": secrets("S")}]}
        for kwargs in ({"current": RUNNING}, {"mode": "first-deploy"}):
            out = render(both, **kwargs)
            self.assertNotEqual(out.returncode, 0, kwargs)
            self.assertIn("both a setting and a secret", out.stderr)
        self.assertNotEqual(render(both, current=RUNNING, allow_drop="S").returncode, 0)

    def test_a_first_deploy_with_no_registered_revision_passes(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A")}]}, mode="first-deploy")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_vanished_container_counts_as_dropping_its_names_that_no_container_keeps(self):
        out = render({"family": "f", "containerDefinitions": [{"name": "other", "environment": env("A", "B")}]}, current=RUNNING)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("api/S", out.stderr)
        self.assertNotIn("api/A", out.stderr)

    def test_names_moved_between_containers_of_the_service_are_not_a_drop(self):
        """First real backend release (run 42011154980): the registered pgbouncer was the placeholder, one container with the
        start-up variables; the real template carries them in the pgbouncer-config sidecar and none in pgbouncer."""
        names = ("AWS_REGION", "CLOUD", "HTTPS_PROXY", "NODE_LOCAL_ADDRESS", "NO_PROXY", "ONEPEEK_CONFIG_PATH", "ONEPEEK_ENV", "ONEPEEK_SERVICE", "ONEPEEK_SERVICES_FILE")
        placeholder = {"family": "f", "containerDefinitions": [{"name": "pgbouncer", "image": "old", "environment": env(*names)}]}
        real = {"family": "f", "containerDefinitions": [{"name": "pgbouncer-config", "environment": env(*names)}, {"name": "pgbouncer", "image": "main"}]}
        out = render(real, current=placeholder)
        self.assertEqual(out.returncode, 0, out.stderr)
        gone = {"family": "f", "containerDefinitions": [{"name": "pgbouncer-config", "environment": env(*names[1:])}, {"name": "pgbouncer", "image": "main"}]}
        out = render(gone, current=placeholder)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("pgbouncer/AWS_REGION", out.stderr)
        self.assertEqual(render(gone, current=placeholder, allow_drop="AWS_REGION").returncode, 0)

    def test_one_offs_are_not_checked_and_an_unknown_mode_refuses(self):
        both = {"family": "f", "containerDefinitions": [{"name": "migrate", "environment": env("S"), "secrets": secrets("S")}]}
        self.assertEqual(render(both, mode="one-off").returncode, 0)
        self.assertNotEqual(render({"family": "f", "containerDefinitions": [{"name": "api"}]}, mode="/no/such/file").returncode, 0)

    def test_current_td_reads_the_services_registered_revision_or_reports_a_first_deploy(self):
        for described, want in (("arn:td/api:7", "current-api.json"), ("None", "first-deploy")):
            aws = f"""case "$*" in *describe-services*) echo {described};; *describe-task-definition*) echo '{json.dumps(RUNNING)}';; esac"""
            out, calls, _ = run_step(FUNCTION + "\ncurrent_td api current-api.json", aws)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout.strip(), want)
            self.assertEqual("describe-task-definition --task-definition arn:td/api:7" in calls, want != "first-deploy")

    def test_an_aws_error_fails_closed_in_every_copy(self):
        for failing in ("describe-services", "describe-task-definition"):
            aws = f"""case "$*" in *{failing}*) echo "AccessDeniedException" >&2; exit 254;; *describe-services*) echo arn:td/api:7;; *describe-task-definition*) echo '{{}}';; esac"""
            out, _, _ = run_step(FUNCTION + "\ncurrent_td api current-api.json", aws)
            self.assertNotEqual(out.returncode, 0, failing)
            self.assertNotIn("first-deploy", out.stdout)
        for text in (TEXT, OPERATE):
            self.assertEqual(text.count("--output text) || return 1"), text.count("current_td() {"))
            self.assertEqual(text.count('--output json > "$2" || return 1'), text.count("current_td() {"))

    def test_an_aws_error_in_the_rollout_registers_nothing(self):
        aws = """case "$*" in *describe-services*) echo "ThrottlingException" >&2; exit 254;; *"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "api"}]}';; *register-task-definition*) echo arn:td/api:8;; esac"""
        out, calls, _ = run_step(step("deploy", "Verify, render, register and update each order"), aws,
                                 {"IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["api"]]'})
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("register-task-definition", calls)

    def test_a_drop_in_the_rollout_stops_before_anything_is_registered(self):
        aws = f"""case "$*" in
{DESCRIBE}
*describe-services*) echo arn:td/api:7;;
*describe-task-definition*) echo '{json.dumps(RUNNING)}';;
*"s3 cp"*) echo '{json.dumps({"family": "f", "containerDefinitions": [{"name": "api", "environment": env("A")}]})}';;
*register-task-definition*) echo arn:td/api:8;;
esac"""
        base = {"IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["api"]]'}
        script = step("deploy", "Verify, render, register and update each order")
        out, calls, _ = run_step(script, aws, base)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("register-task-definition", calls)
        out, calls, _ = run_step(script, aws, {**base, "ALLOW_DROP": "B S", "ROLLOUT": json.dumps([[["PRIMARY", "api:8", "COMPLETED", 1, 1]]])}, files={"ds.py": DESCRIBE_PY})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("register-task-definition", calls)

    def test_the_inputs_reach_the_render(self):
        self.assertEqual(RELEASE[True]["workflow_call"]["inputs"]["allow-drop"]["default"], "")
        roll = next(s for s in RELEASE["jobs"]["deploy"]["steps"] if s.get("id") == "roll")
        self.assertEqual(roll["env"]["ALLOW_DROP"], "${{ inputs.allow-drop }}")
        self.assertIn('render migrate one-off', TEXT)
        self.assertIn('render ops one-off', TEXT)
        self.assertIn('mode=$(current_td "${svc}" "current-${svc}.json")', OPERATE)


INDEX = {
    "onepeek-preprod-api": {"image": "backend", "kind": "service", "service": "api", "order": 1},
    "onepeek-preprod-db-bootstrap": {"image": "backend", "kind": "one-off", "service": "db-bootstrap", "order": 1},
    "onepeek-preprod-migrate": {"image": "backend", "kind": "one-off", "service": "migrate", "order": 1},
    "onepeek-preprod-pgbouncer": {"image": "backend", "kind": "daemon", "service": "pgbouncer", "order": 0},
    "onepeek-preprod-valkey": {"image": "backend", "kind": "daemon", "service": "valkey", "order": 0},
    "onepeek-preprod-web": {"image": "web", "kind": "service", "service": "web", "order": 1},
    "onepeek-preprod-worker": {"image": "backend", "kind": "service", "service": "worker", "order": 1},
}


def families(index: dict, image: str = "backend"):
    aws = f"""case "$*" in *"taskdef/index.json"*) echo '{json.dumps(index)}' > index.json;; esac"""
    out, _, output = run_step(step("deploy", "The families this image rolls"), aws, {"IMAGE": image})
    return out, dict(line.split("=", 1) for line in output.splitlines())


FP = "c" * 64


DAEMON_DIGEST = "sha256:" + "1" * 64


def ecr_builds(count: int = 15, running_at: int = 0) -> list:
    """count sha- builds, newest first; the daemons' running image is the one at position running_at."""
    digests = ["sha256:%064x" % (i + 100) for i in range(count)]
    if running_at is not None and running_at < count:
        digests[running_at] = DAEMON_DIGEST
    return [{"imageDigest": d, "imageTags": ["sha-%012x" % i], "imagePushedAt": "2026-12-%02dT00:00:00+00:00" % (28 - i)}
            for i, d in enumerate(digests)] + [{"imageDigest": "sha256:" + "f" * 64, "imageTags": ["buildcache"],
                                               "imagePushedAt": "2026-12-30T00:00:00+00:00"}]


def daemon_families(running_tags: dict, fingerprint: str = FP, template_fails: str = "", describe_fails: str = "",
                    builds: list | None = None, ecr_fails: bool = False):
    """The index step with a running revision per daemon whose tags are running_tags[svc] (T128, aws-stack §6.3)."""
    builds = ecr_builds() if builds is None else builds
    def tpl(svc: str) -> str:
        return f"*\"taskdef/{svc}.json\"*) " + ("exit 1" if svc == template_fails else f"printf '%s' tmpl-{svc}") + ";;"
    def desc(svc: str) -> str:
        if svc == describe_fails:
            return f"*\"task-definition/{svc}:\"*) exit 254;;"
        tags = [{"key": k, "value": v} for k, v in running_tags.get(svc, {}).items()]
        image = "1.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/backend@" + DAEMON_DIGEST
        td = {"containerDefinitions": [{"name": svc, "image": "mirror/" + svc}, {"name": "config", "image": image}]}
        return f"*\"task-definition/{svc}:\"*) echo '{json.dumps({'taskDefinition': td, 'tags': tags})}';;"
    aws = "case \"$*\" in\n" + f"""*"taskdef/index.json"*) echo '{json.dumps(INDEX)}' > index.json;;
{tpl("pgbouncer")}
{tpl("valkey")}
*"describe-services"*"pgbouncer"*) echo arn:aws:ecs:ap-south-1:1:task-definition/pgbouncer:7;;
*"describe-services"*"valkey"*) echo arn:aws:ecs:ap-south-1:1:task-definition/valkey:4;;
{desc("pgbouncer")}
{desc("valkey")}
*"ecr describe-images"*"onepeek-preprod/backend"*) {"exit 254" if ecr_fails else "echo '" + json.dumps({"imageDetails": builds}) + "'"};;
esac"""
    out, _, output = run_step(step("deploy", "The families this image rolls"), aws, {"SIDECAR_FINGERPRINT": fingerprint})
    return out, dict(line.split("=", 1) for line in output.splitlines())


def tags_for(svc: str, fingerprint: str = FP) -> dict:
    import hashlib
    return {"sidecar-fingerprint": fingerprint, "template-sha256": hashlib.sha256(f"tmpl-{svc}".encode()).hexdigest()}


class DaemonsRollOnlyOnChange(unittest.TestCase):
    """T128: a backend release leaves pgbouncer and valkey running when neither their sidecar code nor template changed."""

    def test_both_unchanged_are_skipped_and_never_recorded(self):
        out, output = daemon_families({"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["api", "worker"]])
        self.assertEqual(json.loads(output["services"]), ["api", "worker"])
        self.assertEqual(json.loads(output["daemon-tags"]), {})
        self.assertIn("pgbouncer is skipped", out.stderr)

    def test_a_changed_fingerprint_or_template_rolls_only_that_daemon(self):
        out, output = daemon_families({"pgbouncer": tags_for("pgbouncer", "d" * 64), "valkey": tags_for("valkey")})
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer"], ["api", "worker"]])
        self.assertEqual(json.loads(output["daemon-tags"]), {"pgbouncer": tags_for("pgbouncer")})
        stale = {**tags_for("valkey"), "template-sha256": "0" * 64}
        out, output = daemon_families({"pgbouncer": tags_for("pgbouncer"), "valkey": stale})
        self.assertEqual(json.loads(output["groups"]), [["valkey"], ["api", "worker"]])
        self.assertIn("template-sha256", out.stderr)

    def test_an_image_near_the_ecr_keep_window_rolls(self):
        """The lifecycle keeps 15 sha- builds: a daemon skipped on an older one would fail to pull it on its next start."""
        same = {"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")}
        out, output = daemon_families(same, builds=ecr_builds(running_at=9))
        self.assertEqual(json.loads(output["groups"]), [["api", "worker"]], out.stderr)
        for position in (10, 14, None):
            out, output = daemon_families(same, builds=ecr_builds(running_at=position))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(output["groups"]), [["pgbouncer", "valkey"], ["api", "worker"]])
            self.assertIn("not among the newest 10 builds", out.stderr)

    def test_unreadable_ecr_builds_roll(self):
        out, output = daemon_families({"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")}, ecr_fails=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer", "valkey"], ["api", "worker"]])
        self.assertIn("could not be read", out.stderr)

    def test_untagged_revisions_roll_once(self):
        out, output = daemon_families({})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer", "valkey"], ["api", "worker"]])
        self.assertEqual(json.loads(output["daemon-tags"]), {"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")})

    def test_no_fingerprint_rolls_and_records_only_the_template(self):
        out, output = daemon_families({"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")}, fingerprint="")
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer", "valkey"], ["api", "worker"]])
        self.assertNotIn("sidecar-fingerprint", json.loads(output["daemon-tags"])["pgbouncer"])

    def test_an_unreadable_template_or_revision_rolls(self):
        same = {"pgbouncer": tags_for("pgbouncer"), "valkey": tags_for("valkey")}
        out, output = daemon_families(same, template_fails="pgbouncer")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer"], ["api", "worker"]])
        out, output = daemon_families(same, describe_fails="valkey")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["valkey"], ["api", "worker"]])

    def test_the_roll_writes_the_tags_on_the_daemon_revision(self):
        aws = """case "$*" in
*"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "c"}]}';;
esac"""
        roll = step("deploy", "Verify, render, register and update each order")
        script = roll.split('if [ "${DRY_RUN}" = "true" ]; then echo "Dry run: rendered')[0] + "cat td-pgbouncer.json; echo; cat td-api.json; echo\n"
        out, _, _ = run_step(script, aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "true", "GITHUB_RUN_ID": "9", "ALLOW_DROP": "",
            "ORDERS": '[["pgbouncer"], ["api"]]', "DAEMON_TAGS": json.dumps({"pgbouncer": tags_for("pgbouncer")}),
        })
        self.assertEqual(out.returncode, 0, out.stderr)
        pgb, api = [json.loads(line) for line in out.stdout.strip().splitlines()[-2:]]
        self.assertEqual({t["key"]: t["value"] for t in pgb["tags"]}["sidecar-fingerprint"], FP)
        self.assertIn("commit", {t["key"] for t in pgb["tags"]})
        self.assertNotIn("sidecar-fingerprint", {t["key"] for t in api["tags"]})

    def test_e7_states_only_a_well_formed_fingerprint(self):
        e7 = step("deploy", "E7.")
        for listed, want in ((f'{{"services": [], "sidecar_fingerprint": "{FP}"}}', FP),
                             ('{"services": [], "sidecar_fingerprint": "nope"}', ""), ('{"services": []}', "")):
            out, _, output = run_step(e7, "", {"SERVICES": "[]", "IMAGE_REF": REF, "REGISTRY": "r"},
                                      extra_stubs={"docker": f"if [ \"$1\" = run ]; then echo '{listed}'; fi"})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn(f"sidecar-fingerprint={want}\n", output)


class RolloutOrder(unittest.TestCase):
    def test_daemons_first_then_services_never_one_offs_never_other_images(self):
        out, output = families(INDEX)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["pgbouncer", "valkey"], ["api", "worker"]])
        self.assertEqual(json.loads(output["services"]), ["pgbouncer", "valkey", "api", "worker"])

    def test_the_web_release_rolls_only_web(self):
        out, output = families(INDEX, "web")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(output["groups"]), [["web"]])

    def test_a_bad_index_entry_refuses(self):
        self.assertNotEqual(families({**INDEX, "x": {"image": "backend", "kind": "sidecar", "service": "x", "order": 0}})[0].returncode, 0)

    def test_order_must_be_a_real_int_names_lowercase_and_services_unique(self):
        ok = {"image": "backend", "kind": "service", "service": "x", "order": 0}
        for bad in (
            {**ok, "order": True},
            {**ok, "service": "Bad_Name"},
            {**ok, "service": "a b"},
            {**ok, "service": 5},
        ):
            self.assertNotEqual(families({**INDEX, "x": bad})[0].returncode, 0, bad)
        self.assertNotEqual(families({**INDEX, "Bad_Family": ok})[0].returncode, 0)
        dup = families({**INDEX, "onepeek-preprod-api2": {**ok, "service": "api"}})[0]
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("twice", dup.stderr)

    def test_a_failed_wait_stops_the_next_order_and_exits_1(self):
        aws = """case "$*" in
*"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "c"}]}';;
*register-task-definition*) echo arn:td/f:1;;
""" + DESCRIBE + """
esac"""
        out, calls, _ = run_step(step("deploy", "Verify, render, register and update each order"), aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["pgbouncer", "valkey"], ["api", "worker"]]',
            "ROLLOUT": '[[["PRIMARY", "f:1", "FAILED", 0, 1]]]'}, files={"ds.py": DESCRIBE_PY})  # fmt: skip
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("did not become stable", out.stdout)
        self.assertIn("update-service --cluster onepeek-preprod --service valkey", calls)
        self.assertNotIn("--service api", calls)
        self.assertNotIn("--service worker", calls)
        self.assertNotIn("--services api --output json", calls)

    def test_each_order_is_stable_before_the_next_starts(self):
        aws = """case "$*" in
*"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "c"}]}';;
*register-task-definition*) echo arn:td/f:1;;
""" + DESCRIBE + """
esac"""
        out, calls, _ = run_step(step("deploy", "Verify, render, register and update each order"), aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["pgbouncer", "valkey"], ["api", "worker"]]',
            "ROLLOUT": '[[["PRIMARY", "f:1", "IN_PROGRESS", 0, 1], ["ACTIVE", "f:0", "COMPLETED", 1, 1]], [["PRIMARY", "f:1", "COMPLETED", 1, 1]]]'},
            files={"ds.py": DESCRIBE_PY})  # fmt: skip
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        ecs = [line for line in calls.splitlines() if "update-service" in line or "--output json" in line and "describe-services" in line]
        order = [("update", "pgbouncer"), ("update", "valkey")] + [("poll", "pgbouncer"), ("poll", "valkey")] * 2 + \
                [("update", "api"), ("update", "worker")] + [("poll", "api"), ("poll", "worker")] * 2
        seen = []
        for line in ecs:
            if "describe-services" in line:
                seen.append(("poll", line.split("--services ", 1)[1].split()[0]))
            else:
                seen.append(("update", line.split("--service ", 1)[1].split()[0]))
        self.assertEqual(seen, order)
        self.assertNotIn("services-stable", calls)

    def test_a_dry_run_renders_every_family_and_changes_nothing(self):
        aws = """case "$*" in *"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "c"}]}';; esac"""
        out, calls, _ = run_step(step("deploy", "Verify, render, register and update each order"), aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "true", "GITHUB_RUN_ID": "9", "ORDERS": '[["pgbouncer"], ["api"]]'})  # fmt: skip
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("rendered 2 task definitions", out.stdout)
        self.assertNotIn("register-task-definition", calls)
        self.assertNotIn("update-service", calls)


NEW, OLD = "onepeek-preprod-SVC:6", "onepeek-preprod-SVC:5"
WANT = "api=arn:aws:ecs:ap-south-1:111111111111:task-definition/onepeek-preprod-api:6 worker=arn:aws:ecs:ap-south-1:111111111111:task-definition/onepeek-preprod-worker:6"


def dep(status, rev, state, running=1, desired=1, dep_id=None):
    return [status, rev, state, running, desired] + ([dep_id] if dep_id else [])


class StableWait(unittest.TestCase):
    """F661: the rollout waits until each service runs the revision it expects, rolled out and alone, not on ECS's
    10-minute waiter; a rollback by ECS (circuit breaker or deploy alarm), a FAILED rollout and the cap fail, saying which."""

    def wait(self, rollout, cap="30", services=WANT):
        aws = "case \"$*\" in\n" + DESCRIBE + "\nesac"
        out, calls, _ = run_step(STABLE_FN + f"rollout_wait {cap} {services}\n", aws, {"ROLLOUT": json.dumps(rollout)},
                                 files={"ds.py": DESCRIBE_PY}, extra_stubs={"sleep": "exit 0"})
        return out, calls

    def test_no_copy_of_the_release_workflows_waits_with_ecs_services_stable(self):
        for name in ("release-ecs.yml", "operate.yml", "release-lock.yml"):
            code = [line for line in (WORKFLOWS / name).read_text(encoding="utf-8").splitlines() if not line.strip().startswith("#")]
            self.assertFalse([line for line in code if "wait services-stable" in line], name)
        roll = step("deploy", "Verify, render, register and update each order")
        self.assertIn('rollout_wait "${cap}" ${expect}', roll)
        self.assertIn('expect="${expect} ${svc}=${arn}"', roll)
        self.assertNotIn("circuit breaker has rolled it back", TEXT)

    def test_the_new_revision_completed_and_alone_passes(self):
        out, calls = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0), dep("ACTIVE", OLD, "COMPLETED")],
                                [dep("PRIMARY", NEW, "COMPLETED"), dep("ACTIVE", OLD, "COMPLETED", 1, 0)],   # old not drained yet
                                [dep("PRIMARY", NEW, "COMPLETED")]])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(calls.count("describe-services --cluster onepeek-preprod --services api --output json"), 3)
        self.assertIn("Stable (each on its expected revision, rolled out, the only deployment): api worker.", out.stdout)

    def test_a_circuit_breaker_rollback_to_the_old_revision_fails_at_once(self):
        # RV-110 finding 1, the real shape: the new deployment FAILED and moved to ACTIVE, the old revision PRIMARY and
        # then COMPLETED. Reading only the PRIMARY's rolloutState called this a success.
        rollback = [[dep("PRIMARY", NEW, "IN_PROGRESS", 0), dep("ACTIVE", OLD, "COMPLETED")],
                    [dep("PRIMARY", OLD, "IN_PROGRESS"), dep("ACTIVE", NEW, "FAILED", 0, 0)],
                    [dep("PRIMARY", OLD, "COMPLETED"), dep("ACTIVE", NEW, "FAILED", 0, 0)]]
        out, calls = self.wait(rollback)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertEqual(calls.count("--services api --output json"), 2)   # at the first sign, not at the cap
        self.assertIn("::error::api was rolled back by ECS (circuit breaker/alarm): ECS deployment circuit breaker: tasks failed to start.", out.stdout)
        self.assertIn("ACTIVE onepeek-preprod-api:6 rolloutState FAILED", out.stdout)
        self.assertIn("(service api) event 14", out.stdout)
        self.assertNotIn("(service api) event 15", out.stdout)   # the 15 newest only
        self.assertNotIn("Stable", out.stdout)
        self.assertNotIn("Timed out", out.stdout)

    def test_a_rollback_whose_failed_deployment_is_already_gone_still_fails(self):
        out, _ = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0), dep("ACTIVE", OLD, "COMPLETED")],
                            [dep("PRIMARY", OLD, "COMPLETED")]])
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS (circuit breaker/alarm)", out.stdout)

    def test_a_poll_before_the_new_deployment_is_listed_does_not_pass(self):
        out, calls = self.wait([[dep("PRIMARY", OLD, "COMPLETED")], [dep("PRIMARY", NEW, "IN_PROGRESS", 0), dep("ACTIVE", OLD, "COMPLETED")],
                                [dep("PRIMARY", NEW, "COMPLETED")]])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(calls.count("--services api --output json"), 3)
        out, _ = self.wait([[dep("PRIMARY", OLD, "COMPLETED")]], cap="0")   # never listed: the cap, never success
        self.assertEqual(out.returncode, 1)
        self.assertIn("Timed out", out.stdout)

    def test_a_stale_describe_right_after_a_put_back_waits_instead_of_reporting_a_rollback(self):
        # F675: a put-back to :5 from :6; the first describe still shows PRIMARY :6 with the earlier :5 deployment ACTIVE.
        # Listing :5 anywhere used to count as seen, so PRIMARY :6 read as "rolled back by ECS" at once.
        out, calls = self.wait([[dep("PRIMARY", NEW, "COMPLETED"), dep("ACTIVE", OLD, "COMPLETED", 1, 0)],
                                [dep("PRIMARY", OLD, "IN_PROGRESS", 0), dep("ACTIVE", NEW, "COMPLETED")],
                                [dep("PRIMARY", OLD, "COMPLETED")]], services=WANT.replace(":6", ":5"))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("rolled back by ECS", out.stdout)
        self.assertEqual(calls.count("--services api --output json"), 3)

    def test_a_put_back_that_ecs_then_rolls_back_still_fails_at_once(self):
        out, calls = self.wait([[dep("PRIMARY", NEW, "COMPLETED"), dep("ACTIVE", OLD, "COMPLETED", 1, 0)],
                                [dep("PRIMARY", OLD, "IN_PROGRESS", 0), dep("ACTIVE", NEW, "COMPLETED")],
                                [dep("PRIMARY", NEW, "IN_PROGRESS"), dep("ACTIVE", OLD, "FAILED", 0, 0)]],
                               services=WANT.replace(":6", ":5"))
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS", out.stdout)
        self.assertEqual(calls.count("--services api --output json"), 3)

    def test_a_redeploy_keyed_on_its_deployment_id_never_passes_on_the_deployment_already_running(self):
        # F675: a forced redeploy keeps the revision, so a stale describe (only the old deployment, COMPLETED, alone)
        # looked done. With <service>=<revision>@<deployment id> only that deployment, PRIMARY and rolled out, is done.
        want = " ".join(w + "@ecs-svc/2" for w in WANT.split())
        out, calls = self.wait([[dep("PRIMARY", NEW, "COMPLETED", dep_id="ecs-svc/1")],
                                [dep("PRIMARY", NEW, "IN_PROGRESS", 0, dep_id="ecs-svc/2"), dep("ACTIVE", NEW, "COMPLETED", dep_id="ecs-svc/1")],
                                [dep("PRIMARY", NEW, "COMPLETED", dep_id="ecs-svc/2")]], services=want)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(calls.count("--services api --output json"), 3)
        out, _ = self.wait([[dep("PRIMARY", NEW, "COMPLETED", dep_id="ecs-svc/1")]], services=want, cap="0")
        self.assertEqual(out.returncode, 1)
        self.assertIn("Timed out", out.stdout)

    def test_a_redeploy_rolled_back_by_ecs_fails_at_once(self):
        # The circuit breaker fails the forced deployment and starts a new one of the same revision: by id, a rollback.
        want = " ".join(w + "@ecs-svc/2" for w in WANT.split())
        out, calls = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0, dep_id="ecs-svc/2"), dep("ACTIVE", NEW, "COMPLETED", dep_id="ecs-svc/1")],
                                [dep("PRIMARY", NEW, "IN_PROGRESS", 1, dep_id="ecs-svc/3")]], services=want)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS", out.stdout)
        self.assertEqual(calls.count("--services api --output json"), 2)
        out, _ = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0, dep_id="ecs-svc/2")],
                            [dep("PRIMARY", NEW, "IN_PROGRESS", 1, dep_id="ecs-svc/3"), dep("ACTIVE", NEW, "FAILED", 0, 0, dep_id="ecs-svc/2")]],
                           services=want)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS", out.stdout)

    def test_a_failed_primary_rollout_fails_at_once(self):
        out, calls = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0)], [dep("PRIMARY", NEW, "FAILED", 0)]])
        self.assertEqual(out.returncode, 1)
        self.assertEqual(calls.count("--services api --output json"), 2)
        self.assertIn("api was rolled back by ECS (circuit breaker/alarm)", out.stdout)

    def test_the_cap_fails_and_says_it_timed_out_not_that_a_breaker_rolled_back(self):
        out, _ = self.wait([[dep("PRIMARY", NEW, "IN_PROGRESS", 0), dep("ACTIVE", OLD, "COMPLETED")]], cap="0")
        self.assertEqual(out.returncode, 1)
        self.assertIn("::error::Timed out: api worker not all on their expected revision, rolled out, after 0 s (no rollback or FAILED rollout seen).", out.stdout)
        self.assertIn("PRIMARY onepeek-preprod-api:6 rolloutState IN_PROGRESS (ECS deployment in progress.); running 0, desired 1, pending 1", out.stdout)
        self.assertNotIn("rolled back by ECS", out.stdout)
        self.assertNotIn("circuit breaker", out.stdout)

    def test_an_unreadable_answer_is_never_success(self):
        for bad in ("ERROR", "GARBLED"):
            with self.subTest(bad):
                out, calls = self.wait([bad])
                self.assertEqual(out.returncode, 1, bad)
                self.assertIn("unreadable 3 times in a row", out.stdout)
                self.assertNotIn("Stable", out.stdout)
                self.assertEqual(calls.count("--services api --output json"), 3)
        out, _ = self.wait(["ERROR", [dep("PRIMARY", NEW, "COMPLETED")]])   # one throttle is polled again, not a failure
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_without_a_rollout_state_only_one_steady_deployment_of_the_revision_is_stable(self):
        out, _ = self.wait([[dep("PRIMARY", NEW, None), dep("ACTIVE", OLD, None)], [dep("PRIMARY", NEW, None)]])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        # RV-110 finding 2: running = desired on the primary, but the old deployment is still there.
        out, _ = self.wait([[dep("PRIMARY", NEW, None), dep("ACTIVE", OLD, None)]], cap="0")
        self.assertEqual(out.returncode, 1)
        out, _ = self.wait([[dep("PRIMARY", NEW, None, 0, 1)]], cap="0")
        self.assertEqual(out.returncode, 1)

    def test_a_service_with_no_expected_revision_is_refused_not_waited_on(self):
        for bad in ("api", "api=", "=x"):
            with self.subTest(bad):
                out, calls = self.wait([[dep("PRIMARY", NEW, "COMPLETED")]], services=bad)
                self.assertEqual(out.returncode, 1, bad)
                self.assertIn("names no expected revision", out.stdout)
                self.assertNotIn("describe-services", calls)

    def test_a_service_scaled_to_0_is_done_once_nothing_runs(self):
        # RV-110 finding 3: a first-deploy service put back to 0 has no revision to go back to; its FAILED deployment is fine.
        out, _ = self.wait([[dep("PRIMARY", NEW, "FAILED", 0, 0)]], services="api=-")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        out, _ = self.wait([[dep("PRIMARY", NEW, "FAILED", 1, 0)]], services="api=-", cap="0")
        self.assertEqual(out.returncode, 1)

    def test_credentials_are_minted_again_right_before_the_rollout_and_the_rollback(self):
        # F668: the role's sessions last 1 h (the role's maximum: no max_session_duration in infra), but the deploy job's
        # steps before the record may take 54 min, the record 5 and the rollout 45, and verify's checks 37 before a 25-minute rollback:
        # expired credentials read as "describe-services unreadable 3 times" and fail a healthy rollout. A fresh session
        # (OIDC, the same role) right before each long step gives it a full hour.
        for job_id, step_id in (("deploy", "previous"), ("finish", "rollback")):
            steps = RELEASE["jobs"][job_id]["steps"]
            first = next(s for s in steps if str(s.get("uses", "")).startswith("aws-actions/configure-aws-credentials@"))
            i = next(i for i, s in enumerate(steps) if s.get("id") == step_id)
            again = steps[i - 1]
            self.assertEqual(again.get("uses"), first["uses"], job_id)
            self.assertEqual(again["with"], first["with"], job_id)
            self.assertLessEqual(again["timeout-minutes"], 2, job_id)
            self.assertEqual(again.get("if"), steps[i].get("if"), job_id)   # it runs exactly when the long step runs
        self.assertIn("id-token", RELEASE["jobs"]["deploy"]["permissions"])
        self.assertIn("id-token", RELEASE["jobs"]["finish"]["permissions"])

    def test_no_stretch_between_role_sessions_outlasts_one(self):
        # F668, RV-111 S3: from each credentials step to the next (or the job's end), the step limits sum to under the role's
        # 1-hour session, so no step can meet expired credentials. The steps with no limit of their own are short checks.
        for job_id in ("deploy", "finish"):
            steps = RELEASE["jobs"][job_id]["steps"]
            mints = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("aws-actions/configure-aws-credentials@")]
            self.assertTrue(mints, job_id)
            # finish's notice and growth guard (its last steps, from notify-sha on) call no AWS, so the last session need
            # not cover their limits (T411).
            last = next((i for i, s in enumerate(steps) if s.get("id") == "notify-sha"), len(steps))
            for s in steps[last:]:
                self.assertNotRegex(json.dumps(s), r"\baws\b|cosign|_gh/actions", s.get("name"))
            for start, end in zip(mints, mints[1:] + [last]):
                stretch = sum(s.get("timeout-minutes", 0) for s in steps[start + 1:end])
                self.assertLessEqual(stretch, 55, (job_id, steps[start].get("name"), stretch))

    def test_the_second_deploy_session_runs_whenever_the_lambda_or_ops_step_runs(self):
        steps = RELEASE["jobs"]["deploy"]["steps"]
        i = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Lambda sandbox functions"))
        again, ops = steps[i - 1], steps[i + 1]
        self.assertTrue(again["name"].startswith("A fresh role session for the lambda and ops steps"), again["name"])
        self.assertTrue(ops["name"].startswith("Verify, render, check the launch settings, register ops"), ops["name"])
        watch = next(s for s in steps if s.get("id") == "bake")   # and whenever the watch runs (T411)
        self.assertEqual(again["if"], "${{ " + ops["if"][4:-3] + " || (" + steps[i]["if"][4:-3] + ") || (" + watch["if"][4:-3] + ") }}")

    def test_the_step_limits_cover_the_caps(self):
        roll = next(s for s in RELEASE["jobs"]["deploy"]["steps"] if s.get("id") == "roll")
        self.assertGreaterEqual(roll["timeout-minutes"], 45)
        self.assertIn("roll_end=$((SECONDS + 2400))", roll["run"])
        self.assertIn('if [ "${cap}" -gt 1500 ]; then cap=1500; fi', roll["run"])
        deploy = RELEASE["jobs"]["deploy"]
        self.assertGreater(deploy["timeout-minutes"], limits_of("deploy"))
        verify = RELEASE["jobs"]["finish"]
        # RV-111 N1: at least 10 minutes over the step limits, for the steps with no limit of their own.
        self.assertGreaterEqual(verify["timeout-minutes"], sum(s.get("timeout-minutes", 0) for s in verify["steps"]) + 10)
        rollback = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("id") == "rollback")
        self.assertGreaterEqual(rollback["timeout-minutes"], 21)
        self.assertIn("rollout_wait 1200 ${expect}", rollback["run"])


# list-tasks and describe-tasks for the healthy wait: TASKS is a JSON list, one entry per poll of a service (the last
# repeats): "ERROR" (list-tasks fails) or the tasks, each [revision, lastStatus, healthStatus].
TASKS_PY = r"""import json, os, sys
listing = "list-tasks" in sys.argv
svc = sys.argv[sys.argv.index("--service-name") + 1] if listing else sys.argv[sys.argv.index("--tasks") + 1].split("_")[0]
polls, path = json.loads(os.environ["TASKS"]), "tasks-" + svc
n = int(open(path).read()) if os.path.exists(path) else 0
poll = polls[min(n if listing else n - 1, len(polls) - 1)]
if listing:
    open(path, "w").write(str(n + 1))
    if poll == "ERROR":
        sys.stderr.write("AccessDeniedException"); sys.exit(254)
    print("\t".join("%s_%d" % (svc, i) for i in range(len(poll))) or "None"); sys.exit(0)
print(json.dumps({"tasks": [{"taskDefinitionArn": "arn:td/" + r.replace("SVC", svc), "lastStatus": s, "healthStatus": h} for r, s, h in poll]}))
"""
HEALTH_AWS = """case "$*" in
*"s3 cp"*) echo '{"family": "f", "containerDefinitions": [{"name": "c"}]}';;
*register-task-definition*) echo arn:td/f:1;;
*list-tasks*|*describe-tasks*) python3 ts.py "$@";;
""" + DESCRIBE + """
esac"""


class FinishWhenHealthy(unittest.TestCase):
    """T411: people are told at healthy; ECS's alarm bake is then watched by the same job with the lock held, and a late
    alarm still puts every service back."""
    ROLLING = [dep("PRIMARY", NEW, "IN_PROGRESS"), dep("ACTIVE", OLD, "COMPLETED", 0, 0)]
    UP = [[NEW, "RUNNING", "HEALTHY"]]
    deploy = RELEASE["jobs"]["deploy"]

    def wait(self, rollout, tasks, cap="30", until="healthy", seen=""):
        out, calls, _ = run_step(STABLE_FN + f"rollout_wait {cap} {WANT}\n", HEALTH_AWS, {
            "ROLLOUT": json.dumps(rollout), "TASKS": json.dumps(tasks), "LOCK_STABLE_UNTIL": until, "LOCK_STABLE_SEEN": seen},
            files={"ds.py": DESCRIBE_PY, "ts.py": TASKS_PY}, extra_stubs={"sleep": "exit 0"})
        return out, calls

    def test_it_ends_at_healthy_before_ecs_completes_the_rollout(self):
        out, calls = self.wait([self.ROLLING], [[[NEW, "RUNNING", "UNKNOWN"]], self.UP])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("Healthy (each on its expected revision", out.stdout)
        self.assertEqual(calls.count("--services api --output json"), 2)   # not on the first, unhealthy poll

    def test_nothing_less_than_healthy_and_alone_is_healthy(self):
        old_runs = [dep("PRIMARY", NEW, "IN_PROGRESS"), dep("ACTIVE", OLD, "COMPLETED", 1, 0)]
        two = [dep("PRIMARY", NEW, "IN_PROGRESS", 2, 2)]
        for rollout, tasks in ((self.ROLLING, [[NEW, "RUNNING", "UNHEALTHY"]]), (self.ROLLING, [[NEW, "PENDING", "HEALTHY"]]),
                               (self.ROLLING, [[OLD, "RUNNING", "HEALTHY"]]), (self.ROLLING, []), (self.ROLLING, "ERROR"),
                               (old_runs, self.UP), (two, self.UP)):
            out, _ = self.wait([rollout], [tasks], cap="0")
            self.assertEqual(out.returncode, 1, (rollout, tasks, out.stdout))
            self.assertIn("Timed out", out.stdout)

    def test_unreadable_tasks_fall_back_to_the_stable_wait(self):
        out, _ = self.wait([self.ROLLING, [dep("PRIMARY", NEW, "COMPLETED")]], ["ERROR"])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_without_the_setting_healthy_is_not_enough_and_no_task_is_read(self):
        out, calls = self.wait([self.ROLLING], [self.UP], cap="0", until="stable")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertNotIn("-tasks", calls)

    def test_a_rollback_before_healthy_fails_at_once_as_today(self):
        out, _ = self.wait([[dep("PRIMARY", OLD, "IN_PROGRESS"), dep("ACTIVE", NEW, "FAILED", 0, 0)]], [self.UP])
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS", out.stdout)

    def roll(self, until):
        rolling = [["PRIMARY", "f:1", "IN_PROGRESS", 1, 1], ["ACTIVE", "f:0", "COMPLETED", 0, 0]]
        return run_step(step("deploy", "Verify, render, register and update each order"), HEALTH_AWS, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["valkey"], ["api", "worker"]]',
            "ROLLOUT": json.dumps([rolling, rolling, [["PRIMARY", "f:1", "COMPLETED", 1, 1]]]), "TASKS": '[[["f:1", "RUNNING", "HEALTHY"]]]',
            "LOCK_STABLE_UNTIL": until}, files={"ds.py": DESCRIBE_PY, "ts.py": TASKS_PY}, extra_stubs={"sleep": "exit 0"})

    def test_the_rollout_passes_every_order_on_to_the_watch(self):
        for until, polls in (("healthy", 1), ("stable", 3)):
            out, calls, output = self.roll(until)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("expected=valkey=arn:td/f:1 api=arn:td/f:1 worker=arn:td/f:1\n", output)
            self.assertIn("stable-at=", output)
            self.assertEqual(calls.count("--services api --output json"), polls, until)

    def recheck(self, then: str):
        """The rollout of both orders (all healthy), then `then` happens to valkey (order 1), then the check before the notice."""
        st = step_of("deploy", "Every service is still healthy")
        up = [["PRIMARY", "f:1", "COMPLETED", 1, 1]]
        aws = 'cd "$(dirname "$0")"\nif [ -e later ]; then case "$*" in *valkey*) ' + then + ";; esac; fi\n" + HEALTH_AWS
        script = ("(\n" + step("deploy", "Verify, render, register and update each order") + "\n)\ntouch later\n"
                  + "export LOCK_STABLE_SEEN=%s LOCK_STABLE_UNTIL=%s\n" % (st["env"]["LOCK_STABLE_SEEN"], st["env"]["LOCK_STABLE_UNTIL"])
                  + "EXPECTED=$(sed -n 's/^expected=//p' \"$GITHUB_OUTPUT\")\n" + script_of(st))
        out, calls, output = run_step(script, aws, {
            "IMAGE_REF": REF, "SIGNING_KEY": "k", "DRY_RUN": "false", "GITHUB_RUN_ID": "9", "ORDERS": '[["valkey"], ["api", "worker"]]',
            "ROLLOUT": json.dumps([up]), "TASKS": '[[["f:1", "RUNNING", "HEALTHY"]]]', "LOCK_STABLE_UNTIL": "healthy"},
            files={"ds.py": DESCRIBE_PY, "ts.py": TASKS_PY}, extra_stubs={"sleep": "exit 0"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)   # it never fails the release
        self.assertIn("stable-at=", output)   # the rollout itself passed
        return out, output

    def test_the_check_before_the_notice_passes_when_every_service_is_still_healthy(self):
        out, output = self.recheck(":")
        self.assertIn("live=true\n", output, out.stdout + out.stderr)
        for svc in ("valkey", "api", "worker"):   # every order's services
            self.assertIn("no older task left): %s." % svc, out.stdout.split("valkey ->")[1])
        self.assertNotIn("::warning::", out.stdout)

    def not_live(self, then: str):
        out, output = self.recheck(then)
        self.assertIn("live=false\n", output, out.stdout)
        self.assertNotIn("live=true", output)
        self.assertIn("::warning::Not every service is healthy right before the notice", out.stdout)
        self.assertNotIn("::error::", out.stdout)   # the release may still succeed
        return out

    def test_an_order_1_service_that_rolls_back_during_order_2_gives_no_live(self):
        for state in ("IN_PROGRESS", "COMPLETED"):
            out = self.not_live("export ROLLOUT='%s'" % json.dumps([[["PRIMARY", "f:0", state, 1, 1]]]))
            self.assertIn("valkey was rolled back by ECS", out.stdout)

    def test_a_task_that_dies_during_the_sandbox_step_gives_no_live_even_when_ecs_calls_the_rollout_completed(self):
        self.not_live("export ROLLOUT='%s' TASKS='[[]]'" % json.dumps([[["PRIMARY", "f:1", "COMPLETED", 0, 1]]]))
        self.not_live("export TASKS='%s'" % json.dumps([[["f:1", "RUNNING", "UNHEALTHY"]]]))

    def test_an_unreadable_check_before_the_notice_gives_no_live(self):
        for rollout in ("ERROR", "GARBLED"):
            self.not_live("export ROLLOUT='[\"%s\"]'" % rollout)
        self.not_live("export TASKS='[\"ERROR\"]'")

    def watch(self, rollout, expected=WANT):
        st = step_of("deploy", "Watch until ECS has finished")
        return run_step(st["run"], HEALTH_AWS, {"ROLLOUT": json.dumps(rollout), "EXPECTED": expected, "LOCK_STABLE_SEEN": st["env"]["LOCK_STABLE_SEEN"]},
                        files={"ds.py": DESCRIBE_PY}, extra_stubs={"sleep": "exit 0"})[0]

    def test_the_watch_waits_for_ecs_and_a_late_alarm_fails_it(self):
        out = self.watch([self.ROLLING, self.ROLLING, [dep("PRIMARY", NEW, "COMPLETED")]])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("Stable (each on", out.stdout)
        out = self.watch([self.ROLLING, [dep("PRIMARY", OLD, "IN_PROGRESS"), dep("ACTIVE", NEW, "FAILED", 0, 0)]])
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("every service is put back", out.stdout)

    def test_a_rollback_between_healthy_and_the_watch_is_seen_even_with_no_trace_of_the_failed_deployment(self):
        out = self.watch([[dep("PRIMARY", OLD, "COMPLETED")]])
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("api was rolled back by ECS", out.stdout)

    def test_a_watch_with_nothing_to_watch_fails(self):
        self.assertEqual(self.watch([[dep("PRIMARY", NEW, "COMPLETED")]], expected="").returncode, 1)

    def test_it_is_off_by_default_and_refused_for_prod(self):
        call = (RELEASE.get("on") or RELEASE.get(True))["workflow_call"]["inputs"]["finish-when"]
        self.assertEqual((call["type"], call["default"], call.get("required", False)), ("string", "stable", False))
        run = step("prepare", "finish-when is stable or healthy")
        for env, value, code in (("preprod", "stable", 0), ("preprod", "healthy", 0), ("prod", "stable", 0), ("prod", "healthy", 1),
                                 ("preprod", "", 1), ("preprod", "Healthy", 1)):
            out, _, _ = run_step(run, "", {"ENVIRONMENT_NAME": env, "FINISH_WHEN": value})
            self.assertEqual(out.returncode, code, (env, value))
        names = [s.get("name", "") for s in RELEASE["jobs"]["prepare"]["steps"]]
        self.assertLess(next(i for i, n in enumerate(names) if n.startswith("finish-when is")), names.index("Take the release lock"))

    def test_the_notice_comes_when_everything_is_live_and_the_watch_right_after_in_the_same_job(self):
        steps = self.deploy["steps"]
        ids = [s.get("id") for s in steps]
        live, bake = steps[ids.index("live")], steps[ids.index("bake")]
        recheck, said = steps[ids.index("live") - 1], steps[ids.index("live") + 1]
        self.assertEqual(ids.index("bake"), ids.index("live") + 2)
        self.assertEqual(recheck["id"], "recheck")   # nothing between the check and the notice
        self.assertTrue(steps[ids.index("live") - 2]["name"].startswith("Verify, render, check the launch settings, register ops"))
        self.assertTrue(steps[-1]["name"].startswith("The ECS rollout phases"))
        for s in (recheck, bake):
            self.assertEqual(s["if"], "${{ !inputs.dry-run && inputs.finish-when == 'healthy' }}")   # success() is implied
        self.assertEqual(live["if"], "${{ !inputs.dry-run && inputs.finish-when == 'healthy' && steps.recheck.outputs.live == 'true' }}")
        self.assertIs(recheck["continue-on-error"], True)   # it hangs or breaks: no live, and the release goes on
        self.assertEqual(recheck["env"]["EXPECTED"], bake["env"]["EXPECTED"])
        self.assertEqual(said["if"], "${{ steps.live.outputs.said == 'true' }}")
        self.assertEqual(self.deploy["outputs"]["said-live"],
                         "${{ steps.live.outcome == 'skipped' && 'no' || steps.live.outputs.said || 'unknown' }}")
        self.assertEqual(live["env"]["PROGRESS"], "watching")
        self.assertNotIn("continue-on-error", bake)   # a failed watch fails deploy, so finish puts every service back
        roll = steps[ids.index("roll")]
        self.assertEqual(roll["env"]["LOCK_STABLE_UNTIL"], "${{ inputs.finish-when == 'healthy' && 'healthy' || 'stable' }}")
        self.assertNotIn("LOCK_STABLE_UNTIL", bake["env"])
        self.assertGreaterEqual(bake["timeout-minutes"] * 60, 1080 + 60)
        self.assertIn("rollout_wait 1080 ${EXPECTED}", bake["run"])

    def test_the_lock_and_the_tag_wait_for_the_watch(self):
        # The deploy job neither ends the lock nor tags; the finish job does both, after the whole deploy job.
        text = json.dumps(self.deploy["steps"])
        self.assertNotIn("git/refs", text)
        self.assertNotIn("lock_finish", text)
        self.assertNotIn("lock_write_phase done", text)
        self.assertIn("deploy", RELEASE["jobs"]["finish"]["needs"])
        # One path, whatever the input: only the last notice reads it (to take "live" back after a dead machine).
        self.assertNotIn("finish-when", json.dumps(RELEASE["jobs"]["finish"]["steps"][:-1]))


class BaselineReadiness(unittest.TestCase):
    """UC-DEL-001 row 7: the shared readiness check always runs, whatever the caller's smoke script does."""
    script = step("finish", "Baseline readiness")

    def test_each_image_checks_its_path_and_a_failure_fails_the_job(self):
        for image, path in (("backend", "/api/status"), ("web", "/sign-in")):
            out, calls, _ = run_step(self.script, "", {"DOMAIN": "d", "IMAGE": image})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("https://d" + path, calls)
            out, _, _ = run_step(self.script, "", {"DOMAIN": "d", "IMAGE": image}, extra_stubs={"curl": "exit 22"})
            self.assertEqual(out.returncode, 22)

    def test_it_is_not_conditional(self):
        st = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("name", "").startswith("Baseline readiness"))
        self.assertEqual(st["if"], "${{ env.VERIFY_RUNS == 'true' }}")   # REL-FAST-2: only verify's own gate


class Smoke(unittest.TestCase):
    def smoke(self, services: str, images: list[str], svc_td: str = "arn:td/x:2"):
        aws = f"""case "$*" in
*describe-services*) echo {svc_td};;
*describe-task-definition*) echo '{json.dumps(images)}';;
esac"""
        return run_step(step("finish", "Every service's task definition"), aws, {"DOMAIN": "d", "IMAGE": "backend", "DIGEST": DIGEST, "SERVICES": services})[0]

    def test_a_daemon_passes_when_its_sidecar_runs_the_digest_whatever_the_order(self):
        sidecar, main = f"x/backend@{DIGEST}", "x/pgbouncer@sha256:" + "e" * 64
        for images in ([sidecar, main], [main, sidecar]):
            out = self.smoke('["pgbouncer"]', images)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_service_on_another_digest_fails(self):
        self.assertEqual(self.smoke('["api"]', ["x/backend@sha256:" + "c" * 64]).returncode, 1)

    def test_a_digest_only_in_the_middle_of_an_image_name_fails(self):
        self.assertEqual(self.smoke('["api"]', [f"x/backend@{DIGEST}-other"]).returncode, 1)


class SmokeScript(unittest.TestCase):
    """UC-DEL-001 row 7: the caller's smoke-script checks the domain without AWS credentials; absent = a warning."""
    script = step("finish", "The repo's own smoke checks")

    def run_smoke(self, path: str, files: dict[str, str] | None = None):
        out, _, _, summary, _ = run_step(self.script, "", {"SCRIPT": path, "DOMAIN": "preprod.example", "AWS_SESSION_TOKEN": "secret-token"}, files, with_summary=True)
        return out, summary

    def test_it_runs_after_the_shared_checks_in_the_same_job(self):
        names = [s.get("name", "") for s in RELEASE["jobs"]["finish"]["steps"]]
        self.assertTrue(any(n.startswith("Every service's task definition") for n in names))
        self.assertTrue(any(n.startswith("The repo's own") for n in names))
        self.assertLess(names.index(next(n for n in names if n.startswith("Baseline readiness"))), names.index(next(n for n in names if n.startswith("The repo's own"))))
        self.assertEqual(RELEASE[True]["workflow_call"]["inputs"]["smoke-script"]["default"], "smoke.sh")

    def test_an_absent_script_is_skipped_with_a_visible_warning(self):
        out, summary = self.run_smoke("smoke.sh")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("::warning::smoke.sh is not in this repository", out.stdout)
        self.assertIn("no smoke.sh", summary)

    def test_a_failing_script_fails_the_smoke_and_so_rolls_back(self):
        self.assertEqual(self.run_smoke("smoke.sh", {"smoke.sh": "exit 3\n"})[0].returncode, 3)
        steps = RELEASE["jobs"]["finish"]["steps"]
        ids = [s.get("id") or s.get("name", "") for s in steps]
        self.assertLess(ids.index(next(i for i in ids if i.startswith("The repo's own"))), ids.index("watch"))
        self.assertIn("steps.watch.outcome != 'success'", steps[ids.index("rollback")]["if"])

    def test_a_passing_script_gets_the_domain_and_no_aws_credentials(self):
        out, _ = self.run_smoke("smoke.sh", {"smoke.sh": 'echo "domain=${DOMAIN} token=${AWS_SESSION_TOKEN:-none}"\n'})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("domain=preprod.example token=none", out.stdout)

    def test_a_path_outside_the_repository_refuses(self):
        for path in ("../x.sh", "/etc/x.sh", ""):
            self.assertEqual(self.run_smoke(path)[0].returncode, 1, path)


# The watch step uses bash 4+ (`mapfile`), as every CI runner has; macOS ships bash 3.2, so local_ci.py (§8a P5) skips
# these on such a laptop. CI and a Linux container always run them.
BASH4 = subprocess.run(["bash", "-c", "mapfile -t x < /dev/null"], capture_output=True).returncode == 0


@unittest.skipUnless(BASH4 or os.environ.get("CI") == "true" and os.environ.get("GITHUB_ACTIONS") == "true",
                     "needs bash 4+ (mapfile); this bash is older")
class Watch(unittest.TestCase):
    def watch(self, known: str, firing: str, seconds: str, services: str = '["api", "worker"]'):
        script = step("finish", "No deploy alarm of the rolled services")
        # The stub answers like AWS: only the alarms among the requested --alarm-names that exist (or are firing).
        aws = f"""want=" $* "
pick() {{ for a in $1; do case "$want" in *" $a "*) printf '%s\\t' "$a";; esac; done; echo; }}
case "$*" in
*"--state-value ALARM"*) pick "{firing}";;
*describe-alarms*) pick "{known}";;
esac"""
        out, calls, _, summary, _ = run_step(script, aws, extra_env={"SERVICES": services}, extra_stubs={"sleep": "exit 0"}, with_summary=True)
        return out, calls, summary

    def test_no_deploy_alarm_at_all_is_a_visible_warning_not_a_silent_pass(self):
        out, _, summary = self.watch("", "", "0")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("::warning::None of the deploy alarms", out.stdout)
        self.assertIn("could not detect a regression", summary)

    def test_no_deploy_alarm_skips_the_check(self):
        # C11: with nothing to poll, the check is skipped out loud.
        out, calls, summary = self.watch("", "", "3")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("--state-value ALARM", calls)
        self.assertIn("the alarm check is skipped", out.stdout)
        self.assertIn("the watch was skipped", summary)
        self.assertNotIn("No deploy alarm firing", out.stdout)

    def test_deploy_alarms_that_exist_are_checked_once_with_no_fixed_bake(self):
        # REL-FAST: ECS bakes each service on its deploy alarms during the rollout (rollback on), so verify checks once.
        out, calls, _ = self.watch("onepeek-preprod-deploy-api-errors", "", "1")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("Checking: onepeek-preprod-deploy-api-errors", out.stdout)
        self.assertEqual(calls.count("--state-value ALARM"), 1)
        self.assertNotIn("sleep", calls)
        self.assertIn("No deploy alarm firing", out.stdout)

    def test_the_rollout_wait_ends_only_after_ecs_s_own_bake(self):
        # The bake moved into ECS: the rollout's wait must still require rolloutState COMPLETED and fail on an ECS rollback.
        roll = step("deploy", "Verify, render, register and update each order")
        # The step calls the one stability wait of the lock's file (T411), which StableWait runs for real.
        self.assertLess(roll.index(". _gh/actions/release-lock/lock.sh"), roll.index("if ! rollout_wait "))
        self.assertIn('state == "COMPLETED"', STABLE_FN)
        self.assertIn("was rolled back by ECS (circuit breaker/alarm)", STABLE_FN)

    def test_an_unreadable_alarm_list_fails_the_watch_and_never_skips_it(self):
        script = step("finish", "No deploy alarm of the rolled services")
        aws = 'echo "An error occurred (AccessDenied) when calling the DescribeAlarms operation" >&2; exit 254'
        out, calls, _, summary, _ = run_step(script, aws, extra_env={"SERVICES": '["api"]'}, extra_stubs={"sleep": "exit 0"}, with_summary=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("skipped", out.stdout + summary)

    def test_an_unreadable_alarm_list_fails_under_the_runners_own_shell_without_pipefail(self):
        # RV-107 B1: a step with no `shell:` runs as `bash -e {0}` on the runner, without pipefail; the step sets it itself.
        script = "set +o pipefail\n" + step("finish", "No deploy alarm of the rolled services")
        aws = 'echo "An error occurred (AccessDenied) when calling the DescribeAlarms operation" >&2; exit 254'
        out, _, _, summary, _ = run_step(script, aws, extra_env={"SERVICES": '["api"]'}, extra_stubs={"sleep": "exit 0"}, with_summary=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("skipped", out.stdout + summary)

    def test_it_asks_for_exactly_the_rolled_services_two_alarms(self):
        _, calls, _ = self.watch("", "", "0")
        self.assertIn("--alarm-names onepeek-preprod-deploy-api-errors onepeek-preprod-deploy-api-latency "
                      "onepeek-preprod-deploy-worker-errors onepeek-preprod-deploy-worker-latency", calls)
        self.assertNotIn("--alarm-name-prefix", calls)

    def test_a_firing_alarm_fails_the_watch(self):
        out, _, _ = self.watch("onepeek-preprod-deploy-api-errors", "onepeek-preprod-deploy-api-errors", "5")
        self.assertEqual(out.returncode, 1)
        self.assertIn("Deploy alarms firing: onepeek-preprod-deploy-api-errors", out.stdout)

    def test_another_services_alarm_does_not_fail_this_release(self):
        # api-critical starts with api-: a prefix watch would have caught it; exact names do not.
        other = "onepeek-preprod-deploy-api-critical-errors onepeek-preprod-deploy-web-latency"
        out, _, _ = self.watch("onepeek-preprod-deploy-api-errors " + other, other, "5", services='["api"]')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_existing_quiet_alarms_pass_without_a_warning(self):
        out, _, summary = self.watch("onepeek-preprod-deploy-api-errors", "", "0")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("warning", out.stdout)
        self.assertEqual(summary, "")

    def test_no_rolled_service_fails_instead_of_watching_nothing(self):
        out, _, _ = self.watch("", "", "0", services="[]")
        self.assertEqual(out.returncode, 1)
        self.assertIn("nothing to watch", out.stdout)

    def test_a_bad_service_name_is_refused(self):
        out, _, _ = self.watch("", "", "0", services='["api; rm -rf /"]')
        self.assertNotEqual(out.returncode, 0)


class WatchRetries(unittest.TestCase):
    def test_the_watch_polls_with_adaptive_retries_so_a_throttle_does_not_roll_back_a_healthy_release(self):
        # F630: the AWS CLI's default is 3 attempts (legacy/standard); a throttled describe-alarms failed the watch.
        watch = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("id") == "watch")
        self.assertEqual(watch["env"]["AWS_RETRY_MODE"], "adaptive")
        self.assertEqual(int(watch["env"]["AWS_MAX_ATTEMPTS"]), 6)
        # Bounded: six attempts of a poll still end inside the step limit, so a hang ends as a failed step (rollback).
        # F658: with the CLI's 60 s connect and read timeouts, one poll of 6 attempts could take 12 minutes, past the step
        # limit, and a step timeout rolls a healthy release back. Each attempt is now at most 5 + 10 s, so the worst poll
        # is 6 x 15 s plus 5 adaptive backoffs of at most 20 s = 190 s. REL-FAST: no window any more, two polls (the
        # alarm list, then the firing ones), and the two worst polls leave at least 90 s before the step limit.
        for line in watch["run"].splitlines():
            if "aws " in line and not line.strip().startswith("#"):
                self.assertIn("--cli-connect-timeout 5 --cli-read-timeout 10", line)
        run = watch["run"]
        self.assertNotIn("SECONDS + 600", run)
        self.assertEqual(run.count("$(poll"), 2)
        worst_poll = 6 * (5 + 10) + 5 * 20
        self.assertGreaterEqual(watch["timeout-minutes"] * 60 - 2 * worst_poll, 90)


class WatchShell(unittest.TestCase):
    def test_the_watch_step_sets_pipefail_itself_as_the_runner_gives_it_none(self):
        # The step has no `shell:`, so the runner runs `bash -e {0}`: poll() is a pipeline whose aws failure must fail it.
        watch = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("id") == "watch")
        self.assertNotIn("shell", watch)
        self.assertNotIn("shell", RELEASE["jobs"]["finish"].get("defaults", {}).get("run", {}))
        self.assertEqual(watch["run"].splitlines()[0], "set -o pipefail   # the runner's `bash -e {0}` has none (RV-107 B1)")


class Assets(unittest.TestCase):
    def test_the_folder_is_the_images_own_sha_12(self):
        # T356: a found image was built from a dev commit, whose sha-<12> the web bundle baked in (RELEASE), so the
        # folder is the image's commit, not the release commit.
        image_commit = "sha-" + "1" * 12
        aws = """case "$*" in *list-objects-v2*--prefix*) echo None;; esac"""
        out, calls, _ = run_step(step("deploy", "Copy /app/dist/assets"), aws, {"IMAGE_REF": REF, "REGISTRY": "r", "DRY_RUN": "false",
                                                                               "IMAGE_COMMIT": image_commit})  # fmt: skip
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"--prefix {image_commit}/", calls)
        self.assertIn(f"s3 sync ./assets-out s3://onepeek-preprod-web-assets/{image_commit}/", calls)
        self.assertNotIn(COMMIT, calls)


class RollbackPutsTheLiveAliasBack(unittest.TestCase):
    """T91 review: finish's rollback puts each sandbox function's live alias back on the version recorded before the
    rollout, read from deploy's own previous_lambda output (deploy's previous output holds the services only)."""

    script = step("finish", "Put every service back on the revision recorded before the rollout")

    def rollback(self, **extra: str):
        return L.run(self.script, keys={L.BACKEND: L.mine()}, **{
            "LOCK_TOKEN": L.TOKEN, "PREVIOUS": json.dumps({"api": "first-deploy"}), "HAS_SANDBOX": "yes",
            "PREVIOUS_LAMBDA": json.dumps({"onepeek-preprod-sandbox-parse": "2"}), **extra})  # fmt: skip

    def test_the_live_alias_goes_back_on_the_recorded_version(self):
        out = self.rollback()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("lambda update-alias --function-name onepeek-preprod-sandbox-parse --name live --function-version 2", out.calls)

    def test_no_sandbox_in_this_release_moves_no_alias(self):
        out = self.rollback(HAS_SANDBOX="")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("update-alias", out.calls)

    def test_deploy_exports_previous_lambda_and_the_rollback_reads_that_output(self):
        self.assertEqual(RELEASE["jobs"]["deploy"]["outputs"]["previous_lambda"], "${{ steps.previous.outputs.previous_lambda }}")
        rollback = next(s for s in RELEASE["jobs"]["finish"]["steps"] if s.get("id") == "rollback")
        self.assertEqual(rollback["env"]["PREVIOUS_LAMBDA"], "${{ needs.deploy.outputs.previous_lambda }}")


class RollbackIssue(unittest.TestCase):
    def test_the_issue_title_names_the_commit(self):
        self.assertIn('--title "Release ${COMMIT} to ${ENVIRONMENT} rolled back"', step("finish", "Open an issue"))


class Notify(unittest.TestCase):
    script = step("finish", "Deployment record")

    def notify(self, watch: str, rollback: str, stable_at: str = "1700000300"):
        gh = 'case "$*" in *"/statuses"*) ;; *deployments*) echo 42;; esac'
        env = {"COMMIT": COMMIT, "NEXT_VERSION": "1.2.3", "DIGESTS": json.dumps({"backend": DIGEST}), "SERVICES": '["api", "worker"]',
               "WATCH": watch, "ROLLBACK": rollback, "STARTED": "1700000000", "STABLE_AT": stable_at, "MERGED_AT": "2023-11-14T22:13:20Z",
               "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "OnePeek/backend-service", "GITHUB_RUN_ID": "9", "GITHUB_SHA": "f" * 40}  # fmt: skip
        out, calls, _, summary, files = run_step(self.script, "", env, extra_stubs={"gh": gh}, with_summary=True)
        return out, calls, summary, {k: json.loads(v) for k, v in files.items() if v}

    def test_a_watched_release_records_a_successful_deployment_and_no_release(self):
        out, calls, summary, files = self.notify("success", "skipped")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("release create", calls)
        self.assertIn("repos/OnePeek/backend-service/deployments --input deployment.json", calls)
        self.assertEqual(files["status.json"]["state"], "success")
        payload = files["deployment.json"]["payload"]
        self.assertEqual((payload["commit"], payload["digests"], payload["services"]), (COMMIT, {"backend": DIGEST}, ["api", "worker"]))
        self.assertEqual(files["deployment.json"]["environment"], "preprod")
        self.assertIn(f"Release {COMMIT} to preprod: success.", summary)

    def test_the_summary_has_the_run_duration_and_merge_to_running_time(self):
        _, _, summary, files = self.notify("success", "skipped")
        self.assertIn("- merge_to_running: 5m 00s", summary)  # merged at 1700000000 (22:13:20Z), stable at 1700000300
        self.assertIn("- duration: ", summary)
        self.assertEqual(files["deployment.json"]["payload"]["merge_to_running"], "5m 00s")
        self.assertIn('- services: ["api", "worker"]', summary)

    def test_a_failed_release_is_recorded_and_announced_as_a_failure(self):
        out, _, summary, files = self.notify("failure", "success", stable_at="")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(files["status.json"]["state"], "failure")
        self.assertIn("::error::Release " + COMMIT + " to preprod: failure, rolled back.", out.stdout)
        self.assertIn("failure, rolled back", summary)
        self.assertIn("not running", summary)

    def test_it_runs_after_any_result_but_never_in_a_dry_run(self):
        job = RELEASE["jobs"]["finish"]
        st = next(s for s in job["steps"] if s.get("name", "").startswith("Deployment record"))
        self.assertIn("always()", job["if"])
        self.assertIn("always()", st["if"])
        self.assertIn("!inputs.dry-run", st["if"])
        self.assertIn("needs.prepare.outputs.commit != ''", st["if"])  # after every run that got past the version
        self.assertIn("deploy", job["needs"])
        # REL-FAST-2: verify's steps are this job's own, so the record reads their outcomes directly.
        self.assertEqual(st["env"]["WATCH"], "${{ steps.watch.outcome }}")
        self.assertEqual(st["env"]["ROLLBACK"], "${{ steps.rollback.outcome }}")
        self.assertEqual(RELEASE["jobs"]["finish"]["outputs"], {"watch": "${{ steps.watch.outcome }}", "rollback": "${{ steps.rollback.outcome }}",
                                                          "ready": "${{ steps.ready.outcome }}"})  # ready: the Slack notice (W1-SLACK-GH)
        # issues: write for the put-back's issue (playbook §5.4a "Rollback on cancel").
        # T356: the API client publish (packages: write) and the tag (contents: write) are finish steps now.
        self.assertEqual(job["permissions"], {"contents": "write", "id-token": "write", "deployments": "write", "issues": "write",
                                              "packages": "write", "actions": "read"})


class ApiClient(unittest.TestCase):
    def test_the_release_publishes_the_stable_version_under_latest(self):
        # T112: until launch the release is the promotion (UC-DEL-001 row 11).
        script = step("finish", "API client. Publish the stable version under latest")
        npm = 'case "$*" in *"pkg get name"*) echo \'"@onepeek/api-client"\';; *view*) exit 1;; esac'
        out, calls, _ = run_step(script, "", {"VERSION": "1.2.3", "GITHUB_SHA": "abcdef1234567890"}, extra_stubs={"npm": npm, "pnpm": ""})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("npm pkg set version=1.2.3\n", calls + "\n")
        self.assertIn("pnpm publish --tag latest", calls)
        self.assertNotIn("--tag next", calls)
        self.assertNotIn("-dev.", calls)

    def test_an_already_published_version_is_a_no_op(self):
        script = step("finish", "API client. Publish the stable version under latest")
        npm = 'case "$*" in *"pkg get name"*) echo \'"@onepeek/api-client"\';; *view*) echo 1.2.3;; esac'
        out, calls, _ = run_step(script, "", {"VERSION": "1.2.3", "GITHUB_SHA": "abcdef1234567890"}, extra_stubs={"npm": npm, "pnpm": ""})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("npm view @onepeek/api-client@1.2.3 version", calls)
        self.assertNotIn("pnpm publish", calls)

    def test_a_version_that_is_not_x_y_z_publishes_nothing(self):
        script = step("finish", "API client. Publish the stable version under latest")
        npm = 'case "$*" in *"pkg get name"*) echo \'"@onepeek/api-client"\';; *view*) exit 1;; esac'
        out, calls, _ = run_step(script, "", {"VERSION": "1.2.3-rc.1", "GITHUB_SHA": "abcdef1234567890"}, extra_stubs={"npm": npm, "pnpm": ""})
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("pnpm publish", calls)

    def test_its_steps_run_in_finish_for_a_clean_backend_watch_only(self):
        # T356: folded into finish (no job, no runner hop); the steps run only after a clean watch with no put-back.
        steps = [s for s in RELEASE["jobs"]["finish"]["steps"] if "clients/typescript" in str(s)]
        self.assertEqual(len(steps), 4)  # pnpm, node, build, publish
        for st in steps:
            for part in ("success()", "!inputs.dry-run", "inputs.image == 'backend'", "steps.watch.outcome == 'success'",
                         "steps.rollback.outcome != 'success'"):
                self.assertIn(part, st["if"])
            self.assertNotIn("always()", st["if"])
            self.assertTrue(step_condition(st["if"], True, {"dry-run": False, "image": "backend"}, {"watch": "success"}))
            self.assertFalse(step_condition(st["if"], True, {"dry-run": False, "image": "web"}, {"watch": "success"}))
            self.assertFalse(step_condition(st["if"], True, {"dry-run": False, "image": "backend"}, {"watch": "failure", "rollback": "success"}))
        for st in steps[2:]:
            self.assertEqual(st["working-directory"], "clients/typescript")
        self.assertNotIn("api-client", RELEASE["jobs"])
        names = [s.get("name", "") for s in RELEASE["jobs"]["finish"]["steps"]]
        self.assertLess(names.index(steps[-1]["name"]), names.index(step_of("finish", "Tag the released commit")["name"]))


PREVIOUS = re.search(r"(previous_deployment\(\) \{.*?\n          \})", OPERATE, re.S).group(1)


class OperateRollbackTarget(unittest.TestCase):
    """Playbook §5.2: a preprod rollback goes to the previous recorded deployment's digest, keyed on the commit."""

    def previous(self, rows: list[tuple[str, str, str]], states: dict[str, str], current: str = COMMIT):
        listing = "\\n".join("\\t".join(r) for r in rows)
        cases = "".join(f'*"deployments/{i}/statuses"*) echo {s};;\n' for i, s in states.items())
        gh = f"""case "$*" in
{cases}*"deployments?environment=preprod"*) printf '{listing}\\n';;
esac"""
        out, calls, _ = run_step(PREVIOUS + f'\nprevious_deployment backend {current}', "", {"GITHUB_REPOSITORY": "OnePeek/backend-service"}, extra_stubs={"gh": gh})
        return out, calls

    def test_the_first_successful_record_older_than_the_running_one_wins(self):
        rows = [("3", COMMIT, DIGEST), ("2", "sha-" + "2" * 12, "sha256:" + "2" * 64), ("1", "sha-" + "1" * 12, "sha256:" + "1" * 64)]
        out, _ = self.previous(rows, {"2": "failure", "1": "success"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.stdout.strip(), "sha-" + "1" * 12 + " sha256:" + "1" * 64)

    def test_an_older_record_marked_inactive_by_github_is_still_a_target(self):
        rows = [("3", COMMIT, DIGEST), ("2", "sha-" + "2" * 12, "sha256:" + "2" * 64)]
        out, _ = self.previous(rows, {"3": "success", "2": "inactive"})
        self.assertEqual(out.stdout.strip(), "sha-" + "2" * 12 + " sha256:" + "2" * 64)

    def test_a_newer_release_than_the_running_one_is_never_a_target(self):
        # A newer release (4) failed and was rolled back, so the services run 3: the target is 2, never 4.
        rows = [("4", "sha-" + "4" * 12, "sha256:" + "4" * 64), ("3", COMMIT, DIGEST), ("2", "sha-" + "2" * 12, "sha256:" + "2" * 64)]
        out, _ = self.previous(rows, {"4": "success", "2": "success"})
        self.assertEqual(out.stdout.strip(), "sha-" + "2" * 12 + " sha256:" + "2" * 64)

    def test_no_record_of_the_running_commit_means_no_target(self):
        rows = [("2", "sha-" + "2" * 12, "sha256:" + "2" * 64), ("1", "sha-" + "1" * 12, "sha256:" + "1" * 64)]
        out, _ = self.previous(rows, {"2": "success", "1": "success"})
        self.assertEqual(out.stdout.strip(), "")

    def test_nothing_is_printed_when_there_is_no_earlier_record(self):
        out, _ = self.previous([("3", COMMIT, DIGEST)], {"3": "success"})
        self.assertEqual(out.stdout.strip(), "")

    def test_preprod_current_is_the_running_commit_tag_and_prod_the_version(self):
        self.assertIn("--include TAGS --query \"tags[?key=='commit'].value | [0]\"", OPERATE)
        self.assertIn('/onepeek/${ENVIRONMENT}/release/${image}/version', OPERATE)
        self.assertIn("'^sha-[0-9a-f]{12}$'", OPERATE)
        self.assertIn('--image-ids "imageTag=${target}"', OPERATE)


class DbBootstrapRoleGuard(unittest.TestCase):
    def guard(self, role: str, migrate: str = "true", dry: str = "false"):
        return run_step(step("prepare", "Refuse at once"), "", {"MIGRATE": migrate, "DRY_RUN": dry, "ROLE": role, "ENVIRONMENT_NAME": "preprod"})[0]

    def test_an_empty_role_on_a_migrating_release_fails_naming_the_variable(self):
        out = self.guard("")
        self.assertEqual(out.returncode, 1)
        self.assertIn("AWS_DB_BOOTSTRAP_ROLE_PREPROD", out.stdout)

    def test_it_passes_with_a_role_without_migrate_or_in_a_dry_run(self):
        self.assertEqual(self.guard("arn:role").returncode, 0)
        self.assertEqual(self.guard("", migrate="false").returncode, 0)
        self.assertEqual(self.guard("", dry="true").returncode, 0)


SERVICES_FILE = """version: 1
defaults: {image: backend}
services:
  api: {triggers: [request]}
  worker: {triggers: [event, job]}
  ops: {triggers: []}
  web: {image: web, triggers: [request]}
"""


class OneServicesFile(unittest.TestCase):
    """Decision 153; delivery-pipelines §13 "Services file a release uses": the copy infra's last apply published."""

    def services(self, image: str):
        aws = f"""case "$*" in *"s3 cp s3://onepeek-preprod-deploy/services.preprod.yaml services.yaml"*) printf '%s' '{SERVICES_FILE}' > services.yaml;; esac"""
        out, calls, output = run_step(step("deploy", "The services file's services for this image"), aws, {"IMAGE": image})
        return out, calls, dict(line.split("=", 1) for line in output.splitlines())

    def test_e7_reads_the_published_copy_in_the_deploy_bucket(self):
        out, calls, output = self.services("backend")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("aws s3 cp s3://onepeek-preprod-deploy/services.preprod.yaml services.yaml", calls)
        self.assertEqual(json.loads(output["services"]), ["api", "worker"])
        self.assertEqual(json.loads(self.services("web")[2]["services"]), ["web"])

    def test_the_gateway_routes_read_the_same_file(self):
        self.assertIn("app api routes --env \"${ENVIRONMENT}\" --services-file services.yaml", step("deploy", "The gateway routes"))

    def test_no_infra_pin_and_no_infra_checkout_in_the_rollout(self):
        self.assertNotIn("infra-version.txt", TEXT)
        steps = RELEASE["jobs"]["deploy"]["steps"]
        self.assertFalse([s for s in steps if "onepeek-infra" in str(s.get("with", {}).get("repository", ""))])
        self.assertNotIn("_infra", json.dumps(steps))



class CosignRegistryLogin(unittest.TestCase):
    """Every cosign verify runs after an ECR login that is unconditional within its job (first live release: 401)."""

    @staticmethod
    def _code_lines(run: str) -> list[str]:
        return [ln.strip() for ln in run.splitlines() if ln.strip() and not ln.strip().startswith(("#", ": "))]

    def test_every_cosign_verify_comes_after_an_unconditional_ecr_login_in_its_job(self):
        import yaml  # noqa: PLC0415
        login_re = re.compile(r"^aws ecr get-login-password \| (cosign|docker) login\b")
        root = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
        for name in ("release-ecs.yml", "operate.yml"):
            wf = yaml.safe_load((root / name).read_text(encoding="utf-8"))
            for job_id, job in wf["jobs"].items():
                job_login = False  # an earlier, unconditional step logged in
                for st in job.get("steps", []):
                    step_login = False  # a login earlier in this same step
                    for line in self._code_lines(str(st.get("run", ""))):
                        if login_re.match(line):
                            step_login = True
                        if line.startswith("cosign verify"):
                            self.assertTrue(job_login or step_login,
                                            f"{name}:{job_id}: cosign verify without an ECR login before it")
                    if step_login and st.get("if") is None:
                        job_login = True


TREE = "7" * 40
GIT = f'echo {TREE}'


class BuildOncePromote(unittest.TestCase):
    """T356 S7 (plan section 3, Contract 4): the release deploys the tested image of its tree (tree-<tree sha>, signed,
    labelled with the tree) with no build and no test of its own; only when there is none does build-image.yml build it."""

    lookup = step_of("prepare", "The tested image of this tree")
    promote = step_of("deploy", "Promote the image")

    def run_lookup(self, python: str, dry_run: str = "false", extra: str = ""):
        env = {"IMAGE": "backend", "SIGNING_KEY": "awskms:///alias/k", "DRY_RUN": dry_run, "RELEASE_COMMIT": COMMIT, "EXTRA": extra}
        return run_step(self.lookup["run"], aws_stub(IN_ECR), env, extra_stubs={"python3": python, "git": GIT}, with_summary=True)

    def run_promote(self, python: str, found: str = "true"):
        env = {"IMAGE": "backend", "SIGNING_KEY": "awskms:///alias/k", "DIGEST": DIGEST, "FOUND": found, "REGISTRY": "r",
               "IMAGE_COMMIT": DEV_COMMIT}
        return run_step(self.promote["run"], aws_stub(IN_ECR), env, extra_stubs={"python3": python, "git": GIT}, with_summary=True)

    def test_the_found_image_path_runs_no_build_job(self):
        for image in ("backend", "web"):
            for migrate in (True, False):
                self.assertNotIn("build", JobGraph._simulate(image, migrate, False, found=True), (image, migrate))
        self.assertIn("needs.prepare.outputs.found != 'true'", RELEASE["jobs"]["build"]["if"])

    def test_no_job_of_ours_builds_scans_signs_or_tests_an_image(self):
        # The build, scan, SBOM, signature and tests are build-image.yml's (and the dev push's); the release only promotes.
        # The one exception is build-extra (the sandbox image, which no dev build makes; BuildExtra).
        words = re.compile(r"docker (buildx )?build|setup-buildx|trivy|syft|cosign (sign|attest)|pytest|pnpm (run )?test|vitest|playwright", re.I)
        for name, job in RELEASE["jobs"].items():
            for st in job.get("steps", []) if name != "build-extra" else []:
                self.assertNotRegex(str(st.get("run", "")) + str(st.get("uses", "")), words, f"{name}: {st.get('name') or st.get('uses')}")
        self.assertNotRegex(str({k: v for k, v in RELEASE["env"].items() if not k.startswith("SYFT_")}), words)  # build-extra's

    def test_the_missing_image_path_calls_build_image_yml_to_push_the_tree(self):
        job = RELEASE["jobs"]["build"]
        self.assertRegex(job["uses"], r"^OnePeek/\.github/\.github/workflows/build-image\.yml@[0-9a-f]{40}$")
        self.assertEqual(job["with"], {"runner": "${{ inputs.runner }}", "image": "${{ inputs.image }}", "environment": "${{ inputs.environment }}",
                                       "push": True, "role-to-assume": "${{ inputs.role-to-assume }}", "signing-key": "${{ inputs.signing-key }}"})  # fmt: skip
        for part in ("needs.prepare.outputs.found != 'true'", "!inputs.dry-run", "needs.prepare.outputs.skip != 'true'",
                     "needs.prepare.outputs.attempt == format('{0}', github.run_attempt)"):
            self.assertIn(part, job["if"])
        for image in ("backend", "web"):
            self.assertIn("build", JobGraph._simulate(image, True, False, found=False), image)
        # The outputs the release reads are ones build-image.yml declares.
        build = yaml.safe_load((WORKFLOWS / "build-image.yml").read_text(encoding="utf-8"))
        declared = set(build[True]["workflow_call"]["outputs"])
        self.assertTrue({m for m in re.findall(r"needs\.build\.outputs\.([\w-]+)", TEXT)} <= declared)
        self.assertIn("image-ref", declared)

    def test_a_found_image_is_passed_on_with_no_build(self):
        python = f'echo found=true; echo digest={DIGEST}; echo image-ref=r@{DIGEST}; echo commit={DEV_COMMIT}; echo reason='
        out, calls, output, summary, _ = self.run_lookup(python)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"image_identity.py lookup --name onepeek-preprod --image backend --key awskms:///alias/k --tree {TREE} --release-commit {COMMIT}", calls)
        self.assertIn("found=true", output)
        self.assertIn(f"digest={DIGEST}", output)
        self.assertIn(f"commit={DEV_COMMIT}", output)
        self.assertIn("no build", summary)
        self.assertNotIn("::warning::", out.stdout)

    def test_a_missing_or_refused_image_goes_to_the_build_with_its_reason(self):
        out, _, output, summary, _ = self.run_lookup(f'echo found=false; echo commit={COMMIT}; echo "reason=its signature does not verify"')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("found=false", output)
        self.assertIn("::warning::No verified image of tree " + TREE + ": its signature does not verify", out.stdout)
        self.assertIn("build fallback", summary)

    def test_an_unreadable_registry_fails_the_release_not_the_lookup(self):
        out, _, output, _, _ = self.run_lookup("echo AccessDeniedException >&2; exit 1")
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("found=", output)

    def test_a_dry_run_reads_the_recorded_release_and_looks_nothing_up(self):
        out, calls, _, _, _ = self.run_lookup(f"echo found=true; echo digest={DIGEST}", dry_run="true")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("image_identity.py recorded", calls)
        self.assertNotIn(" lookup ", calls)
        self.assertNotIn("--image sandbox", calls)
        # With an extra image its recorded signature is checked too, and a bad one fails the dry run.
        out, calls, output, _, _ = self.run_lookup('case "$*" in *sandbox*) echo digest=extra;; *) echo found=true;; esac', dry_run="true", extra="sandbox")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("image_identity.py recorded --name onepeek-preprod --image sandbox", calls)
        self.assertNotIn("digest=extra", output)
        out, _, _, _, _ = self.run_lookup('case "$*" in *sandbox*) exit 1;; esac', dry_run="true", extra="sandbox")
        self.assertNotEqual(out.returncode, 0)

    def test_promote_checks_both_paths_and_names_the_path(self):
        python = f'echo tagged=put >> "$GITHUB_OUTPUT"; echo commit={DEV_COMMIT} >> "$GITHUB_OUTPUT"'
        for found, path in (("true", f"found tree-{TREE}, no build"), ("false", "built by build-image.yml")):
            out, calls, _, summary, _ = self.run_promote(python, found)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn(f"image_identity.py promote --name onepeek-preprod --image backend --key awskms:///alias/k --tree {TREE} --digest {DIGEST} --environment preprod", calls)
            self.assertIn(path, summary)

    def test_promote_refuses_an_image_of_another_commit_or_a_refused_image(self):
        out, _, _, _, _ = self.run_promote(f'echo tagged=put >> "$GITHUB_OUTPUT"; echo commit=sha-{"2" * 12} >> "$GITHUB_OUTPUT"')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("nothing is deployed", out.stdout)
        out, _, _, _, _ = self.run_promote('echo "::error::backend is refused: its info.onepeek.tree label is x"; exit 1')
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(self.promote["if"], "${{ !inputs.dry-run }}")


class RolloutPhases(unittest.TestCase):
    """T356 S7 (plan Q3): the ECS rollout phases from the service events, in the run summary; it only reads."""
    NAME = "The ECS rollout phases"
    st = step_of("deploy", NAME)

    def test_it_writes_the_phases_and_only_describes(self):
        ds = DESCRIBE_PY.replace('"(service %s) event %d" % (svc, i)', '["(service %s) has started 1 tasks: (task x)." % svc, '
                                 '"(service %s) registered 1 targets in (target-group y)" % svc, "(service %s) has stopped 1 running tasks: (task z)." % svc, '
                                 '"(service %s) other" % svc][i % 4]')
        out, calls, _, summary, _ = run_step(self.st["run"], "case \"$*\" in " + DESCRIBE + " esac", {"SERVICES": '["api"]'},
                                             files={"ds.py": ds}, with_summary=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        for phase in ("task started", "healthy", "old task stopped"):
            self.assertIn("| api | 2026-11-14 22:", summary)
            self.assertIn(f"| {phase} |", summary)
        self.assertEqual({line.split()[1] for line in calls.splitlines() if line.startswith("aws ")}, {"ecs"})
        self.assertNotRegex(calls, r"update-service|register-task-definition|put-|delete-")

    def test_a_failed_read_never_fails_the_release(self):
        out, _, _ = run_step(self.st["run"], "exit 254", {"SERVICES": '["api", "worker"]'})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.st["timeout-minutes"], 2)
        self.assertIn("steps.roll.outcome != 'skipped'", self.st["if"])


class SkippedBuildBranch(unittest.TestCase):
    """The build job is skipped whenever the tested image of the tree is found (T356 S7); every job below it must still
    run (v1.12.5 web release: skipped jobs above left later jobs unrun, so no digest was recorded)."""

    STATUS = re.compile(r"always\(\)|cancelled\(\)|failure\(\)|success\(\)")

    def test_every_job_below_the_build_calls_a_status_function(self):
        root = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
        jobs = yaml.safe_load((root / "release-ecs.yml").read_text(encoding="utf-8"))["jobs"]

        def ancestors(job_id: str) -> set[str]:
            found: set[str] = set()
            todo = [job_id]
            while todo:
                needs = jobs[todo.pop()].get("needs", [])
                for need in [needs] if isinstance(needs, str) else needs:
                    if need not in found:
                        found.add(need)
                        todo.append(need)
            return found

        below = [j for j in jobs if "build" in ancestors(j)]
        self.assertEqual(below, ["db-bootstrap", "deploy", "finish"])
        for job_id in below:
            self.assertRegex(str(jobs[job_id].get("if", "")), self.STATUS,
                             f"release-ecs.yml:{job_id}: below a skipped build job, so it needs !cancelled() or always()")


class JobGraph(unittest.TestCase):
    """Foundation-reset W2.1 and T356 S7: each job waits about a minute for a runner, so the release is prepare (lock,
    order, version and the image lookup), the build only when no verified image of the tree exists (build-image.yml),
    db-bootstrap (a reusable-workflow call under its own role), deploy (promote and roll) and finish (verify, rollback,
    record, unlock, API client, tag and the Slack notice). A found image runs 3 or 4 jobs, a build 4 or 5; a caller that
    names extra images gets build-extra beside them (the sandbox image)."""

    JOBS = ["prepare", "build", "build-extra", "db-bootstrap", "deploy", "finish"]
    NO_EXTRA = [j for j in JOBS if j != "build-extra"]

    def test_the_job_count_is_pinned(self):
        self.assertEqual(list(RELEASE["jobs"]), self.JOBS)

    @staticmethod
    def _simulate(image: str, migrate: bool, dry_run: bool, found: bool = True, build: str = "success",
                  extra: str = "", build_extra: str = "success") -> list[str]:
        """Evaluates every job's needs and `if` the way Actions does, with every job that runs succeeding (build, build-extra: their result)."""
        attempt = 1
        inputs = {"image": image, "migrate": migrate, "dry-run": dry_run, "environment": "preprod", "extra-images": extra}
        result: dict[str, str] = {}
        outputs = {"prepare": {"skip": "false", "attempt": str(attempt), "found": "true" if found or dry_run else "false"},
                   "deploy": {"previous": ""}}

        def evaluate(expr: str) -> bool:
            e = expr.strip()
            e = e[3:-2] if e.startswith("${{") else e
            e = re.sub(r"contains\(needs\.\*\.result, '(\w+)'\)", lambda m: repr(m.group(1) in result.values()), e)
            e = re.sub(r"format\('\{0\}', github\.run_attempt\)", repr(str(attempt)), e)
            e = re.sub(r"needs\.([\w-]+)\.outputs\.([\w-]+)", lambda m: repr(outputs.get(m.group(1), {}).get(m.group(2), "")), e)
            e = re.sub(r"needs\.([\w-]+)\.result", lambda m: repr(result[m.group(1)]), e)
            e = re.sub(r"inputs\.([\w-]+)", lambda m: repr(inputs[m.group(1)]), e)
            e = e.replace("!cancelled()", "True").replace("always()", "True")
            e = e.replace("&&", " and ").replace("||", " or ")
            e = re.sub(r"!(?!=)", " not ", e)
            return bool(eval(e, {"__builtins__": {}}))  # noqa: S307  (the workflow's own expressions, in a test)

        ran = []
        for name, job in RELEASE["jobs"].items():
            if "if" in job:
                go = evaluate(job["if"])
            else:  # the implicit success(): every needed job succeeded
                go = all(result[n] == "success" for n in needs_of(name))
            result[name] = {"build": build, "build-extra": build_extra}.get(name, "success") if go else "skipped"
            if go:
                ran.append(name)
        return ran

    def test_the_jobs_that_run_come_from_evaluating_the_conditions(self):
        for image in ("backend", "web"):
            # Found: the tested image of the tree is promoted, nothing is built.
            self.assertEqual(self._simulate(image, True, False), ["prepare", "db-bootstrap", "deploy", "finish"], image)
            self.assertEqual(self._simulate(image, False, False), ["prepare", "deploy", "finish"], image)
            # Not found: build-image.yml builds it, then the same jobs.
            self.assertEqual(self._simulate(image, True, False, found=False), self.NO_EXTRA, image)
            self.assertEqual(self._simulate(image, False, False, found=False), ["prepare", "build", "deploy", "finish"], image)
            # A dry run reads the recorded release back and builds and deploys nothing live.
            self.assertEqual(self._simulate(image, True, True), ["prepare", "deploy", "finish"], image)
            self.assertEqual(self._simulate(image, True, True, found=False), ["prepare", "deploy", "finish"], image)

    def test_a_failed_build_stops_before_db_bootstrap_and_deploy_and_finish_still_runs(self):
        for build in ("failure", "cancelled"):
            self.assertEqual(self._simulate("backend", True, False, found=False, build=build), ["prepare", "build", "finish"], build)

    def test_the_extra_image_is_built_beside_a_found_or_a_built_main_image(self):
        run = lambda **kw: self._simulate("backend", True, kw.pop("dry_run", False), extra="sandbox", **kw)  # noqa: E731
        self.assertEqual(run(), ["prepare", "build-extra", "db-bootstrap", "deploy", "finish"])
        self.assertEqual(run(found=False), self.JOBS)
        self.assertEqual(run(dry_run=True), ["prepare", "deploy", "finish"])
        # A sandbox image that did not end built, scanned, signed and recorded deploys nothing; finish still runs.
        for bad in ("failure", "cancelled", "skipped"):
            for found in (True, False):
                self.assertNotIn("deploy", run(found=found, build_extra=bad), (bad, found))
                self.assertIn("finish", run(found=found, build_extra=bad), (bad, found))

    def test_the_stages_run_in_order(self):
        self.assertEqual(needs_of("build"), ["prepare"])
        self.assertEqual(needs_of("db-bootstrap"), ["prepare", "build"])
        self.assertEqual(needs_of("build-extra"), ["prepare"])
        self.assertEqual(needs_of("deploy"), ["prepare", "build", "build-extra", "db-bootstrap"])
        self.assertEqual(needs_of("finish"), ["prepare", "build", "build-extra", "db-bootstrap", "deploy"])

    def test_only_finish_has_packages_write_and_the_build_call_keeps_packages_read(self):
        # T356: the API client publish is a finish step; the build call grants build-image.yml's web job packages: read.
        for name, job in RELEASE["jobs"].items():
            perms = job.get("permissions") or {}
            self.assertEqual(perms.get("packages") == "write", name == "finish", name)
        self.assertEqual(RELEASE["jobs"]["build"]["permissions"], {"contents": "read", "id-token": "write", "packages": "read"})
        self.assertNotIn("packages: write", str(RELEASE.get("permissions", "")))

    def test_no_registry_password_is_handled_for_the_scan(self):
        # Trivy authenticates to ECR from the AWS credentials the credentials step exported.
        for word in ("TRIVY_PASSWORD", "TRIVY_USERNAME", "scanner-secret", "add-mask"):
            # The release-lock functions mask the App token and role session they mint again inside a wait (playbook §5.4a).
            text = re.sub(r"# --- release-lock begin.*?# --- release-lock end ---", "", TEXT, flags=re.S)
            self.assertNotIn(word, text.replace("# No registry password: Trivy reads", ""), word)
        self.assertNotRegex(TEXT, r"(?m)^[^#\n]*>>\s*\"?\$GITHUB_ENV")

    def test_every_verify_step_before_the_rollback_has_a_limit_and_the_job_limit_exceeds_them_all(self):
        # A job timeout cancels the job, so the rollback would never run: a hang must end as a failed step.
        job = RELEASE["jobs"]["finish"]
        steps = job["steps"]
        rollback = next(i for i, s in enumerate(steps) if s.get("id") == "rollback")
        trivial = ("This run attempt holds", "The deploy job finished its rollout")
        for s in steps[:rollback]:
            if "run" in s and not s.get("name", "").startswith(trivial):
                self.assertIn("timeout-minutes", s, s.get("name"))
        smoke = next(s for s in steps if s.get("name", "").startswith("The repo's own smoke checks"))
        self.assertEqual(smoke["timeout-minutes"], 10)
        self.assertGreater(job["timeout-minutes"], sum(s.get("timeout-minutes", 0) for s in steps))
        self.assertGreaterEqual(job["timeout-minutes"], 55)

    def test_every_deploy_step_has_a_limit_and_the_job_limit_exceeds_them_all(self):
        # A job timeout ends deploy as cancelled, and verify (the rollback) runs only after a failed deploy.
        job = RELEASE["jobs"]["deploy"]
        for s in job["steps"]:
            if "run" in s and not s.get("name", "").startswith("This run attempt holds"):
                self.assertIn("timeout-minutes", s, s.get("name"))
        self.assertGreater(job["timeout-minutes"], limits_of("deploy"))

    def test_no_step_gating_a_change_runs_after_a_failure(self):
        # No always() or cancelled() in the build, deploy or verify steps before the rollback, so the lock-attempt
        # check (and every earlier step) gates every change.
        for name in ("deploy", "finish"):
            steps = RELEASE["jobs"][name]["steps"]
            if name == "finish":   # up to the rollback and its own fresh role session (F668), which share its `if`; the
                # guard is its first step (always(): it also gates the record), so nothing runs before it either way
                steps = steps[1:next(i for i, s in enumerate(steps) if s.get("id") == "rollback") - 1]
            for s in steps:
                if name == "finish" and "inputs.publish-rules" in str(s.get("if")):
                    continue   # the old rules (T435) go out after a cancel too; their condition names the lock-attempt check itself
                if name == "finish" and fetches_code(s):
                    continue   # only fills _gh, for the unlock, which always runs (T411): it changes nothing, so it gates nothing
                if s.get("name", "").startswith(RolloutPhases.NAME):
                    continue   # a read-only summary (RolloutPhases): it changes nothing, so it gates nothing
                self.assertNotRegex(str(s.get("if", "")), r"always\(\)|cancelled\(\)", f"{name}: {s.get('name') or s.get('uses')}")

    def test_e7_runs_for_the_backend_only(self):
        e7 = next(s for s in RELEASE["jobs"]["deploy"]["steps"] if s.get("name", "").startswith("E7."))
        self.assertEqual(e7["if"], "${{ inputs.image == 'backend' }}")

    def test_no_job_is_a_matrix(self):
        # Matrix outputs are last-writer-wins; the build records every image's digest in one step instead.
        for name, job in RELEASE["jobs"].items():
            self.assertNotIn("strategy", job, name)
        self.assertNotIn("matrix.", TEXT)

    def test_each_stage_keeps_the_steps_time_limits(self):
        # delivery-pipelines §5: build 20, migrate 15, rollout 20, watch 12, now on the steps of the merged jobs. F661 (ruling
        # 2026-11-15): the rollout is 45, each order's rollout and deploy-alarm bake up to 25 minutes, all within 40.
        def limit(job, match):
            return next(s for s in RELEASE["jobs"][job]["steps"] if match(s))["timeout-minutes"]
        # T356: the build's own limits are build-image.yml's; the lookup and the promote are seconds of work.
        self.assertEqual(limit("prepare", lambda s: s.get("id") == "image"), 5)
        self.assertEqual(limit("deploy", lambda s: s.get("id") == "promote"), 1)
        self.assertEqual(limit("deploy", lambda s: s.get("name", "").startswith("Verify, render, register and run the migrate")), 15)
        self.assertEqual(limit("deploy", lambda s: s.get("id") == "roll"), 45)
        # REL-FAST (2026-11-18): the bake is ECS's own, inside the rollout; the watch is one alarm check after the smoke
        # checks: two worst bounded polls (190 s each, F658) and 100 s to spare.
        self.assertEqual(limit("finish", lambda s: s.get("id") == "watch"), 8)
        for name, job in RELEASE["jobs"].items():
            if "steps" in job:
                self.assertGreaterEqual(job["timeout-minutes"], limits_of(name), name)

    def test_the_deploy_steps_are_in_stage_order(self):
        names = [s.get("name", "") for s in RELEASE["jobs"]["deploy"]["steps"]]
        order = ["This run attempt holds", "Promote the image", "Verify, render, register and run the migrate", "Copy /app/dist/assets",
                 "E7.", "The gateway routes", "Record every service's current task definition",
                 "Verify, render, register and update each order", "Lambda sandbox", "Verify, render, check the launch settings, register ops"]
        found = [next(i for i, n in enumerate(names) if n.startswith(o)) for o in order]
        self.assertEqual(found, sorted(found))


class VerifyRollsBack(unittest.TestCase):
    """UC-DEL-001 row 9, E2, E3: a failed rollout, ops registration, smoke or watch puts every service back."""
    job = RELEASE["jobs"]["finish"]

    def test_it_runs_after_a_deploy_that_failed_once_the_rollout_had_started(self):
        # REL-FAST-2: the verify steps' condition is the job's VERIFY_RUNS (the old verify job's `if`, less !cancelled(),
        # which every verify step still carries through its implicit success() or its own !cancelled()).
        self.assertEqual(self.job["env"]["VERIFY_RUNS"], "${{ !inputs.dry-run && (needs.deploy.result == 'success' || "
                                                         "(needs.deploy.result == 'failure' && needs.deploy.outputs.previous != '')) }}")
        # previous is recorded right before the rollout: a failed migrate, assets or E7 never rolls back.
        names = [s.get("id") or s.get("name", "") for s in RELEASE["jobs"]["deploy"]["steps"]]
        self.assertEqual(names.index("previous") + 1, names.index("roll"))
        for before in ("migrate", "rules", "Copy /app/dist/assets", "e7"):  # migrate, rules, e7: ids
            self.assertLess(names.index(next(n for n in names if n.startswith(before))), names.index("previous"))
        self.assertEqual(RELEASE["jobs"]["deploy"]["outputs"]["previous"], "${{ steps.previous.outputs.previous }}")

    def test_a_failed_deploy_skips_smoke_and_watch(self):
        st = next(s for s in self.job["steps"] if s.get("name", "").startswith("The deploy job finished its rollout"))
        for result, code in (("success", 0), ("failure", 1)):
            out, _, _ = run_step(st["run"], "", {"DEPLOY_RESULT": result})
            self.assertEqual(out.returncode, code, result)
        names = [s.get("id") or s.get("name", "") for s in self.job["steps"]]
        check = names.index(st["name"])
        for later in ("ready", "Every service's task definition", "The repo's own", "watch"):  # ready: Baseline readiness
            i = names.index(next(n for n in names if n.startswith(later)))
            self.assertGreater(i, check, later)
            self.assertNotIn("always()", str(self.job["steps"][i].get("if", "")), later)
            self.assertNotIn("cancelled()", str(self.job["steps"][i].get("if", "")), later)

    def test_the_rollback_runs_unless_the_watch_passed_and_never_after_a_failed_lock_check(self):
        steps = {s.get("id"): s for s in self.job["steps"] if s.get("id")}
        self.assertEqual(steps["rollback"]["if"], "${{ !cancelled() && env.VERIFY_RUNS == 'true' && steps.guard.outcome == 'success' && "
                                                  "steps.creds.outcome == 'success' && steps.watch.outcome != 'success' }}")
        self.assertEqual(steps["rollback"]["env"]["PREVIOUS"], "${{ needs.deploy.outputs.previous }}")
        names = [s.get("id") or s.get("name", "") for s in self.job["steps"]]
        end = names.index("Record the end in the release lock (done after a clean watch, locked after a stable rollback)")
        self.assertEqual(names[end - 2:end + 1], ["rollback", "Open an issue naming the failure", names[end]])
        self.assertEqual(names[:2], ["guard", "creds"])
        issue = self.job["steps"][end - 1]
        self.assertEqual(issue["if"], "${{ !cancelled() && steps.rollback.outcome == 'success' }}")

    def test_every_verify_step_runs_only_when_verify_runs_and_the_finish_steps_always_after_them(self):
        # REL-FAST-2: verify's steps, then the deployment record and the unlock (always()), in one job.
        steps = self.job["steps"]
        names = [s.get("id") or s.get("name", "") for s in steps]
        end = names.index(next(n for n in names if n.startswith("Record the end in the release lock")))
        for s in steps[1:end + 1]:
            if fetches_code(s):   # the lock's code, for the unlock too, so whatever happened (T411)
                self.assertIn("always()", s["if"], s["name"])
            elif "inputs.publish-rules" in s["if"]:   # the old rules (T435): also after a rules step that stopped the release before the rollout
                self.assertIn("steps.guard.outcome == 'success'", s["if"], s["name"])
            elif s.get("name", "") != "Open an issue naming the failure":   # runs only after the rollback, itself gated
                self.assertIn("env.VERIFY_RUNS == 'true'", s["if"], s.get("name") or s.get("id"))
        unlock = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Release the release lock"))
        after = [s.get("name") or s.get("uses") for s in steps[end + 1:unlock + 1]]
        self.assertTrue(after[0].startswith("Deployment record"), after)
        for s in steps[end + 1:unlock + 1]:
            self.assertIn("always()", s["if"], s.get("name") or s.get("uses"))
        self.assertIn("always()", self.job["if"])
        # T356: the folded tail after the unlock: the API client and the tag only after a clean watch (success()), the
        # result record and the notice after any result (always()).
        for s in steps[unlock + 1:]:
            label = s.get("name") or s.get("uses")
            gate = "success()" if ("clients/typescript" in str(s) or s.get("id") == "tag") else "always()"
            self.assertIn(gate, s["if"], label)
        self.assertEqual(steps[-1]["name"], "One release notice to Slack")


class LockCodeReachesTheLastJob(unittest.TestCase):
    """T411: the job that ends the lock (finish, unlock) gets the lock's code from the take's own job output, so no fetch
    can fail between a rollout and its unlock. Only with no such copy is it checked out, twice at most."""

    JOBS = (("release-ecs.yml", "finish", "prepare"), ("operate.yml", "unlock", "lock"))

    def steps(self, name: str, job: str) -> list[dict]:
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"][job]["steps"]

    def walk(self, steps: list[dict], copied: bool, *checkouts: str) -> tuple[int, bool]:
        """How many checkouts run with these results, and whether the job is still green (no step may hide a failure)."""
        copy, *fetches = [s for s in steps if fetches_code(s)]
        self.assertEqual((copy["id"], copy["if"], len(fetches)), ("lock-copy", "${{ always() }}", 2))
        ok, outcomes, ran = True, {}, 0
        for step in fetches:
            self.assertNotIn("continue-on-error", step)
            expr = step["if"].replace("steps.lock-copy.outputs.ok", repr("true" if copied else ""))
            if step_condition(expr, ok, {}, outcomes):
                outcomes[step.get("id", "again")] = checkouts[ran]
                ok = ok and checkouts[ran] == "success"
                ran += 1
        return ran, ok

    def test_no_checkout_runs_with_a_copy_and_a_failed_first_checkout_is_retried_without_one(self):
        for name, job, _ in self.JOBS:
            steps = self.steps(name, job)
            self.assertEqual(self.walk(steps, True), (0, True), name)
            self.assertEqual(self.walk(steps, False, "success"), (1, True), name)
            for bad in ("failure", "cancelled"):
                self.assertEqual(self.walk(steps, False, bad, "success"), (2, False), name)
            # The job is red after a failed checkout, so the unlock and what it needs run whatever happened before.
            unlock = next(i for i, s in enumerate(steps) if s.get("name") == "Release the release lock")
            needed = [steps[unlock], steps[unlock - 1]] + [s for s in steps if s.get("id") == "role"]
            self.assertEqual({s["if"] for s in needed}, {"${{ always() }}"}, name)

    def test_the_code_is_fetched_before_any_step_that_needs_it_and_the_same_way_twice(self):
        for name, job, _ in self.JOBS:
            steps = self.steps(name, job)
            last = max(i for i, s in enumerate(steps) if fetches_code(s))
            first = min(i for i, s in enumerate(steps) if s.get("uses") == USES or "_gh/actions/release-lock/lock.sh" in str(s.get("run", "")) and not fetches_code(s))
            self.assertLess(last, first, name)
            _copy, one, two = (s for s in steps if fetches_code(s))
            self.assertEqual((one["uses"], one["with"]), (two["uses"], two["with"]), name)
            self.assertEqual(one["with"]["ref"], "${{ job.workflow_sha }}")

    def test_with_no_checkout_at_all_a_rolling_release_is_put_back_and_the_lock_freed(self):
        for name, job, take_job in self.JOBS:
            doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
            self.assertEqual(doc["jobs"][take_job]["outputs"]["lock-code"], "${{ steps.take.outputs.code }}")
            steps = self.steps(name, job)
            copy = [s for s in steps if fetches_code(s)][0]
            self.assertEqual(copy["env"], {"LOCK_CODE": "${{ needs.%s.outputs.lock-code }}" % take_job})
            taken = L.run(L.TAKE)
            self.assertEqual(taken.returncode, 0, taken.stdout + taken.stderr)
            code = next(line for line in taken.output.splitlines() if line.startswith("code=")).removeprefix("code=")
            self.assertLess(len(code), 100_000)   # one environment string holds 128 KiB on Linux
            end = script_of(next(s for s in steps if s.get("name") == "Release the release lock"))
            # The action runs from the restored files, not from this repository's.
            end, moved = re.subn(r"^export GITHUB_ACTION_PATH=.*$", 'export GITHUB_ACTION_PATH="$PWD/_gh/actions/release-lock"', end, flags=re.M)
            self.assertEqual(moved, 1)
            restore = copy["run"] + "\ncmp _gh/actions/release-lock/lock.sh " + str(ACTION_DIR / "lock.sh") + "\ntest -s _gh/actions/release-lock/action.yml\n"
            for token in (L.TOKEN, ""):   # the put-back finds its record with no token output too
                out = L.run(restore + end, keys={L.BACKEND: L.mine("rolling", previous=L.PREV)}, checkout=False, LOCK_CODE=code, LOCK_TOKEN=token, GH_TOKEN="gh")
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                for svc, td in L.PREV.items():
                    self.assertIn(f"--service {svc} --task-definition {td}", out.calls)
                self.assertEqual(out.keys, {}, name)

    def test_a_missing_or_broken_copy_leaves_the_checkouts_to_run(self):
        for name, job, _ in self.JOBS:
            copy = [s for s in self.steps(name, job) if fetches_code(s)][0]
            for code in ("", "bm90IGEgdGFy"):
                out = L.run(copy["run"] + "\ntest ! -e _gh\n", checkout=False, LOCK_CODE=code)
                self.assertEqual((out.returncode, out.output), (0, ""), out.stdout + out.stderr)
                self.assertIn("::warning::", out.stdout)

    def test_the_put_back_mode_runs_in_a_failed_or_cancelled_job_and_no_other_mode_does(self):
        self.assertEqual(ACTION["runs"]["steps"][0]["if"], "${{ inputs.mode == 'put-back' || success() }}")


if __name__ == "__main__":
    unittest.main()
