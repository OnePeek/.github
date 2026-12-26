"""scripts/image_identity.py: the image identity checks of release CD (T356 CI/CD under 10 min and reliable, plan
Contract 4; release-ecs.yml S7). A fake registry stands in for ECR, SSM and cosign.
Run: python -m unittest discover -s scripts -p 'test_*.py'"""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import image_identity as ii

TREE = "a" * 40
OTHER_TREE = "b" * 40
REVISION = "c" * 40
DIGEST = "sha256:" + "d" * 64
OTHER_DIGEST = "sha256:" + "e" * 64
KEY = "awskms:///alias/onepeek-preprod-image-signing"
LABELS = {ii.TREE_LABEL: TREE, ii.REVISION_LABEL: REVISION}


class FakeRegistry:
    """tags: tag -> digest; labels: digest -> labels; bad: digests whose signature does not verify."""

    registry = "111111111111.dkr.ecr.ap-south-1.amazonaws.com"

    def __init__(self, tags=None, labels=None, bad=(), ssm=None):
        self.tags = dict(tags or {})
        self.label_map = labels if labels is not None else {DIGEST: LABELS}
        self.bad = set(bad)
        self.ssm_values = dict(ssm or {})
        self.puts: list[tuple[str, str]] = []
        self.ssm_calls: list[tuple[str, ...]] = []

    def ref(self, digest):
        return "%s/onepeek-preprod/backend@%s" % (self.registry, digest)

    def digest_of(self, tag):
        return self.tags.get(tag)

    def labels(self, digest):
        return self.label_map.get(digest, {})

    def verify(self, digest, key):
        return "no matching signatures" if digest in self.bad or key != KEY else ""

    def put_tag(self, digest, tag):
        self.puts.append((digest, tag))
        self.tags[tag] = digest

    def ssm(self, *args):
        self.ssm_calls.append(args)
        name = args[args.index("--name") + 1]
        return self.ssm_values.get(name.rsplit("/", 1)[-1], "") + "\n"


class Identity(unittest.TestCase):
    def test_the_build_of_this_tree_passes(self):
        self.assertEqual(ii.identity_problem(LABELS, TREE), "")

    def test_a_label_of_another_tree_is_named(self):
        problem = ii.identity_problem({**LABELS, ii.TREE_LABEL: OTHER_TREE}, TREE)
        self.assertIn("label is " + OTHER_TREE, problem)
        self.assertIn("release tree is " + TREE, problem)

    def test_no_labels_or_a_bad_revision_is_named(self):
        self.assertIn("no info.onepeek.tree label", ii.identity_problem(None, TREE))
        self.assertIn("no info.onepeek.tree label", ii.identity_problem({}, TREE))
        self.assertIn("not a 40 hex commit", ii.identity_problem({ii.TREE_LABEL: TREE, ii.REVISION_LABEL: "main"}, TREE))
        self.assertIn("not a 40 hex commit", ii.identity_problem({ii.TREE_LABEL: TREE}, TREE))

    def test_the_release_tag_is_the_images_own_commit(self):
        self.assertEqual(ii.commit_tag(REVISION), "sha-" + "c" * 12)
        with self.assertRaises(ii.Refused):
            ii.commit_tag("c" * 12)

    def test_the_arm64_manifest_of_an_index(self):
        index = {"manifests": [{"digest": "sha256:1", "platform": {"os": "linux", "architecture": "amd64"}},
                               {"digest": "sha256:2", "platform": {"os": "linux", "architecture": "arm64"}},
                               {"digest": "sha256:3", "platform": {"os": "unknown", "architecture": "unknown"}}]}
        self.assertEqual(ii.platform_manifest(index), "sha256:2")
        with self.assertRaises(ii.Refused):
            ii.platform_manifest({"manifests": index["manifests"][:1]})


class TagDecision(unittest.TestCase):
    def test_put_when_the_tag_is_new(self):
        self.assertEqual(ii.tag_decision(None, DIGEST, "sha-x"), "put")
        self.assertEqual(ii.tag_decision("", DIGEST, "sha-x"), "put")

    def test_keep_when_the_tag_is_already_on_this_digest(self):
        self.assertEqual(ii.tag_decision(DIGEST, DIGEST, "sha-x"), "keep")

    def test_refuse_when_the_tag_is_on_another_digest(self):
        with self.assertRaises(ii.Refused) as why:
            ii.tag_decision(OTHER_DIGEST, DIGEST, "sha-x")
        self.assertIn("immutable", str(why.exception))


class Lookup(unittest.TestCase):
    def test_a_signed_image_of_this_tree_is_found(self):
        reg = FakeRegistry(tags={"tree-" + TREE: DIGEST})
        out = ii.lookup(reg, TREE, KEY, "sha-" + "f" * 12)
        self.assertEqual((out["found"], out["digest"], out["commit"], out["reason"]), ("true", DIGEST, "sha-" + "c" * 12, ""))
        self.assertEqual(out["image-ref"], reg.ref(DIGEST))

    def test_no_image_of_this_tree_goes_to_the_build(self):
        out = ii.lookup(FakeRegistry(), TREE, KEY, "sha-" + "f" * 12)
        self.assertEqual((out["found"], out["commit"]), ("false", "sha-" + "f" * 12))
        self.assertIn("no image tree-" + TREE, out["reason"])
        self.assertNotIn("digest", out)

    def test_a_bad_signature_goes_to_the_build(self):
        reg = FakeRegistry(tags={"tree-" + TREE: DIGEST}, bad={DIGEST})
        out = ii.lookup(reg, TREE, KEY, "sha-" + "f" * 12)
        self.assertEqual((out["found"], out["commit"]), ("false", "sha-" + "f" * 12))
        self.assertIn("signature does not verify", out["reason"])
        self.assertNotIn("digest", out)
        self.assertEqual(ii.lookup(reg, TREE, "awskms:///alias/other", "sha-x")["found"], "false")  # another key

    def test_a_label_mismatch_goes_to_the_build(self):
        reg = FakeRegistry(tags={"tree-" + TREE: DIGEST}, labels={DIGEST: {**LABELS, ii.TREE_LABEL: OTHER_TREE}})
        out = ii.lookup(reg, TREE, KEY, "sha-x")
        self.assertEqual(out["found"], "false")
        self.assertIn("label is " + OTHER_TREE, out["reason"])


class Promote(unittest.TestCase):
    def promote(self, reg, digest=DIGEST):
        return ii.promote(reg, digest, TREE, KEY, "preprod", "backend")

    def test_a_new_release_tag_is_put_and_recorded(self):
        reg = FakeRegistry()
        out = self.promote(reg)
        self.assertEqual(reg.puts, [(DIGEST, "sha-" + "c" * 12)])
        self.assertEqual((out["tagged"], out["commit"], out["digest"]), ("put", "sha-" + "c" * 12, DIGEST))
        names = [c[c.index("--name") + 1] for c in reg.ssm_calls]
        values = [c[c.index("--value") + 1] for c in reg.ssm_calls]
        self.assertEqual(names, ["/onepeek/preprod/release/backend/digest", "/onepeek/preprod/release/backend/commit"])
        self.assertEqual(values, [DIGEST, "sha-" + "c" * 12])

    def test_a_re_run_keeps_the_tag(self):
        reg = FakeRegistry(tags={"sha-" + "c" * 12: DIGEST})
        self.assertEqual(self.promote(reg)["tagged"], "keep")
        self.assertEqual(reg.puts, [])
        self.assertEqual(len(reg.ssm_calls), 2)

    def test_a_tag_on_another_digest_refuses_and_records_nothing(self):
        reg = FakeRegistry(tags={"sha-" + "c" * 12: OTHER_DIGEST})
        with self.assertRaises(ii.Refused):
            self.promote(reg)
        self.assertEqual((reg.puts, reg.ssm_calls), ([], []))

    def test_a_label_mismatch_refuses_and_tags_nothing(self):
        reg = FakeRegistry(labels={DIGEST: {**LABELS, ii.TREE_LABEL: OTHER_TREE}})
        with self.assertRaises(ii.Refused) as why:
            self.promote(reg)
        self.assertIn("label is " + OTHER_TREE, str(why.exception))
        self.assertEqual((reg.puts, reg.ssm_calls), ([], []))

    def test_a_bad_signature_refuses_and_tags_nothing(self):
        reg = FakeRegistry(bad={DIGEST})
        with self.assertRaises(ii.Refused) as why:
            self.promote(reg)
        self.assertIn("signature does not verify", str(why.exception))
        self.assertEqual((reg.puts, reg.ssm_calls), ([], []))

    def test_a_digest_that_is_not_sha256_refuses(self):
        for digest in ("", "sha256:abc", "latest"):
            with self.assertRaises(ii.Refused):
                self.promote(FakeRegistry(), digest)


class TagTree(unittest.TestCase):
    """build-image.yml's last step (T411): tree-<tree> goes on a pushed, signed digest, or another image is used."""
    TAG = "tree-" + TREE

    def tag(self, reg):
        with redirect_stdout(io.StringIO()) as out:
            return ii.tag_tree(reg, DIGEST, TREE, KEY), out.getvalue()

    def test_a_signed_image_gets_the_tag(self):
        reg = FakeRegistry()
        out, said = self.tag(reg)
        self.assertEqual((out["digest"], out["image-ref"], out["tagged"]), (DIGEST, reg.ref(DIGEST), "put"))
        self.assertEqual(reg.puts, [(DIGEST, self.TAG)])
        self.assertEqual(said, "")
        self.assertEqual(ii.lookup(reg, TREE, KEY, "sha-x")["found"], "true")

    def test_an_image_that_died_before_the_tag_is_never_found(self):
        # Pushed and unsigned, or signed and untagged: no tree- tag, so the release builds.
        for reg in (FakeRegistry(bad={DIGEST}), FakeRegistry()):
            self.assertEqual(ii.lookup(reg, TREE, KEY, "sha-x")["found"], "false")

    def test_an_unsigned_image_or_one_of_another_tree_is_never_tagged(self):
        for reg in (FakeRegistry(bad={DIGEST}), FakeRegistry(labels={DIGEST: {**LABELS, ii.TREE_LABEL: OTHER_TREE}})):
            with self.assertRaises(ii.Refused):
                self.tag(reg)
            self.assertEqual(reg.puts, [])

    def test_a_re_run_on_the_same_digest_keeps_the_tag(self):
        reg = FakeRegistry(tags={self.TAG: DIGEST})
        self.assertEqual((self.tag(reg)[0]["tagged"], reg.puts), ("keep", []))

    def test_another_runs_verified_image_is_used(self):
        both = {DIGEST: LABELS, OTHER_DIGEST: {**LABELS, ii.REVISION_LABEL: "9" * 40}}
        early = FakeRegistry(tags={self.TAG: OTHER_DIGEST}, labels=both)
        late = FakeRegistry(labels=both)   # the other run tags between our read and our put

        def lost(digest, tag):
            late.tags[tag] = OTHER_DIGEST
            raise subprocess.CalledProcessError(254, "aws ecr put-image", stderr="ImageTagAlreadyExistsException")
        late.put_tag = lost
        for reg in (early, late):
            out, said = self.tag(reg)
            self.assertEqual((out["digest"], out["image-ref"], out["tagged"], out["commit"]),
                             (OTHER_DIGEST, reg.ref(OTHER_DIGEST), "other", "sha-" + "9" * 12))
            self.assertIn("::notice::", said)
            self.assertEqual(reg.puts, [])

    def test_an_old_image_that_does_not_verify_keeps_its_tag_and_ours_is_used(self):
        reg = FakeRegistry(tags={self.TAG: OTHER_DIGEST}, bad={OTHER_DIGEST})
        out, said = self.tag(reg)
        self.assertEqual((out["digest"], out["tagged"], reg.puts), (DIGEST, "none", []))
        self.assertEqual(reg.tags, {self.TAG: OTHER_DIGEST})
        self.assertIn("::notice::", said)
        self.assertIn("signature does not verify", said)
        self.assertIn("no tree- tag names it, so a release of this tree builds again", said)

    def test_a_put_that_fails_for_another_reason_fails(self):
        reg = FakeRegistry()

        def denied(digest, tag):
            raise subprocess.CalledProcessError(254, "aws ecr put-image", stderr="AccessDeniedException")
        reg.put_tag = denied
        with mock.patch.object(ii.sys, "stderr", io.StringIO()) as err, self.assertRaises(subprocess.CalledProcessError):
            self.tag(reg)
        self.assertIn("AccessDeniedException", err.getvalue())


class Recorded(unittest.TestCase):
    def test_the_recorded_release_is_read_back_signature_verified(self):
        reg = FakeRegistry(ssm={"digest": DIGEST, "commit": "sha-" + "c" * 12})
        out = ii.recorded(reg, KEY, "preprod", "backend")
        self.assertEqual((out["found"], out["digest"], out["commit"]), ("true", DIGEST, "sha-" + "c" * 12))

    def test_a_recorded_digest_that_does_not_verify_refuses(self):
        with self.assertRaises(ii.Refused):
            ii.recorded(FakeRegistry(ssm={"digest": DIGEST, "commit": "sha-x"}, bad={DIGEST}), KEY, "preprod", "backend")


class Main(unittest.TestCase):
    def main(self, argv, reg):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "output")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": path}), redirect_stdout(io.StringIO()) as out:
                code = ii.main(argv, registry_type=lambda name, image: reg)
            written = Path(path).read_text(encoding="utf-8") if os.path.exists(path) else ""
        return code, written, out.getvalue()

    def test_lookup_writes_its_outputs(self):
        code, written, _ = self.main(["lookup", "--name", "n", "--image", "backend", "--key", KEY, "--tree", TREE,
                                      "--release-commit", "sha-x"], FakeRegistry(tags={"tree-" + TREE: DIGEST}))
        self.assertEqual(code, 0)
        self.assertIn("found=true\n", written)
        self.assertIn("digest=%s\n" % DIGEST, written)

    def test_tag_writes_the_image_to_use(self):
        code, written, _ = self.main(["tag", "--name", "n", "--image", "backend", "--key", KEY, "--tree", TREE,
                                      "--digest", DIGEST], FakeRegistry())
        self.assertEqual(code, 0)
        self.assertIn("digest=%s\n" % DIGEST, written)
        self.assertIn("tagged=put\n", written)

    def test_a_refused_promote_exits_1_with_the_reason_and_no_outputs(self):
        reg = FakeRegistry(labels={DIGEST: {**LABELS, ii.TREE_LABEL: OTHER_TREE}})
        code, written, out = self.main(["promote", "--name", "n", "--image", "backend", "--key", KEY, "--tree", TREE,
                                        "--digest", DIGEST, "--environment", "preprod"], reg)
        self.assertEqual(code, 1)
        self.assertEqual(written, "")
        self.assertIn("::error::backend %s is refused: its info.onepeek.tree label is %s" % (DIGEST, OTHER_TREE), out)

    def test_a_tree_that_is_not_40_hex_stops_before_any_call(self):
        def never(name, image):
            raise AssertionError("no registry call")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ii.main(["lookup", "--name", "n", "--image", "backend", "--key", KEY, "--tree", "HEAD"], never), 1)
        self.assertIn("not a 40 hex tree sha", out.getvalue())


class RegistryCalls(unittest.TestCase):
    """The real Registry's ECR answers: a missing tag is None, any other error stops (never read as "not found")."""

    def registry(self, answer):
        def run(args, **_):
            if args[:2] == ["aws", "sts"]:
                return subprocess.CompletedProcess(args, 0, "111111111111\n", "")
            return answer(args)
        patch = mock.patch.object(ii.subprocess, "run", side_effect=run)
        patch.start()
        self.addCleanup(patch.stop)
        return ii.Registry("onepeek-preprod", "backend")

    def test_the_repository_and_registry(self):
        reg = self.registry(lambda a: subprocess.CompletedProcess(a, 0, "", ""))
        self.assertEqual(reg.ref(DIGEST), "111111111111.dkr.ecr.ap-south-1.amazonaws.com/onepeek-preprod/backend@" + DIGEST)

    def test_a_tag_is_read_and_a_missing_tag_is_none(self):
        reg = self.registry(lambda a: subprocess.CompletedProcess(a, 0, DIGEST + "\n", ""))
        self.assertEqual(reg.digest_of("tree-" + TREE), DIGEST)
        reg = self.registry(lambda a: subprocess.CompletedProcess(a, 254, "", "An error occurred (ImageNotFoundException)"))
        self.assertIsNone(reg.digest_of("tree-" + TREE))

    def test_any_other_ecr_error_raises(self):
        reg = self.registry(lambda a: subprocess.CompletedProcess(a, 254, "", "An error occurred (AccessDeniedException)"))
        with mock.patch.object(ii.sys, "stderr", io.StringIO()), self.assertRaises(subprocess.CalledProcessError):
            reg.digest_of("tree-" + TREE)

    def test_verify_uses_the_key_and_reports_cosigns_last_line(self):
        seen = []

        def answer(a):
            seen.append(a)
            return subprocess.CompletedProcess(a, 1, "", "Error: no matching signatures\nmain.go: error during command execution")
        reg = self.registry(answer)
        self.assertEqual(reg.verify(DIGEST, KEY), "main.go: error during command execution")
        self.assertEqual(seen[-1][:2], ["cosign", "verify"])
        self.assertIn("--key", seen[-1])
        self.assertEqual(seen[-1][seen[-1].index("--key") + 1], KEY)
        self.assertEqual(seen[-1][-1], reg.ref(DIGEST))


if __name__ == "__main__":
    unittest.main()
