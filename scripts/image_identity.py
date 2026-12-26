#!/usr/bin/env python3
"""Image identity for release CD (T356 CI/CD under 10 min and reliable, plan Contract 4; release-ecs.yml S7).

The dev build (build-image.yml) pushes each tested tree once as <registry>/<name>/<image>:tree-<40 hex tree sha>,
labelled org.opencontainers.image.revision=<commit> and info.onepeek.tree=<tree>, signed with the image-signing key.
A release of a commit whose tree is that tree deploys that exact image instead of building again:

  image_identity.py lookup  --name onepeek-preprod --image backend --tree <tree> --key <cosign key> --release-commit sha-<12>
  image_identity.py tag     --name onepeek-preprod --image backend --tree <tree> --key <cosign key> --digest sha256:...
  image_identity.py promote --name onepeek-preprod --image backend --tree <tree> --key <cosign key> --digest sha256:...
  image_identity.py recorded --name onepeek-preprod --image backend --environment preprod --key <cosign key>

lookup (release-ecs.yml prepare): `found=true` only when tree-<tree> exists, its signature verifies against the key the
release uses today, its info.onepeek.tree label equals the release tree and its revision label is a commit. Anything
else is `found=false` with the reason (the release then builds through build-image.yml: never a silent skip); an
unreadable ECR answer fails (exit 1), it never reads as "not found".
tag (build-image.yml, its last step before the result, T411): the same checks on the digest it pushed and signed, then
tree-<tree> on that digest, so the tag always names a complete image. When the tag is already on another image (another
run won), that image is used if it passes the same checks; if it does not, the tag stays as it is (immutable) and the
digest of this run is used. The output `digest` is the image to use.
promote (release-ecs.yml deploy, both paths): the same signature and label checks, then the release tag
sha-<12 of the image's revision> on the same manifest (ECR put-image, seconds), then the SSM release record (digest,
commit). A tree label that differs from the release tree, a signature that does not verify, or a release tag already on
another digest refuses (exit 1).
recorded (dry run): the digest and commit the SSM release record names, signature verified.

Outputs are `key=value` lines appended to $GITHUB_OUTPUT (stdout when unset). Standard library only; aws and cosign
come from the runner (cosign is logged in to ECR by the calling step).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

TREE = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
TREE_LABEL = "info.onepeek.tree"
REVISION_LABEL = "org.opencontainers.image.revision"
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = INDEX_TYPES + ("application/vnd.oci.image.manifest.v1+json",
                                "application/vnd.docker.distribution.manifest.v2+json")


class Refused(Exception):
    """The image is not this release's: the reason is the message."""


def identity_problem(labels: dict | None, tree: str) -> str:
    """Why an image with these labels is not the build of `tree`, or '' when it is."""
    labels = labels if isinstance(labels, dict) else {}
    have = labels.get(TREE_LABEL)
    if not have:
        return "it has no %s label" % TREE_LABEL
    if have != tree:
        return "its %s label is %s, the release tree is %s" % (TREE_LABEL, have, tree)
    if not TREE.match(str(labels.get(REVISION_LABEL) or "")):
        return "its %s label %r is not a 40 hex commit" % (REVISION_LABEL, labels.get(REVISION_LABEL))
    return ""


def commit_tag(revision: str) -> str:
    """The release tag of an image built from `revision`: sha-<12> (decision 159; the dev commit, not the release's)."""
    if not TREE.match(revision or ""):
        raise Refused("revision %r is not a 40 hex commit" % revision)
    return "sha-" + revision[:12]


def platform_manifest(index: dict, arch: str = "arm64") -> str:
    """The digest of the linux/<arch> manifest in an image index."""
    for entry in index.get("manifests") or []:
        platform = entry.get("platform") or {}
        if platform.get("os") == "linux" and platform.get("architecture") == arch:
            return entry["digest"]
    raise Refused("its image index has no linux/%s manifest" % arch)


def tag_decision(existing: str | None, digest: str, tag: str) -> str:
    """put (no such tag yet), keep (the tag is already on this digest: a re-run) or refuse (on another digest)."""
    if not existing:
        return "put"
    if existing == digest:
        return "keep"
    raise Refused("%s is already on %s, not on %s (ECR tags are immutable)" % (tag, existing, digest))


def emit(values: dict) -> None:
    lines = "".join("%s=%s\n" % (k, v) for k, v in values.items())
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(lines)
    else:
        sys.stdout.write(lines)


class Registry:
    """The calls to ECR, SSM and cosign (one place, so the logic above is tested without AWS)."""

    def __init__(self, name: str, image: str):
        self.repository = "%s/%s" % (name, image)
        self.registry = self._aws("sts", "get-caller-identity", "--query", "Account", "--output", "text").strip() + \
            ".dkr.ecr.%s.amazonaws.com" % os.environ.get("AWS_REGION", "ap-south-1")

    @staticmethod
    def _aws(*args: str) -> str:
        return subprocess.run(["aws", *args], check=True, capture_output=True, text=True).stdout

    def ref(self, digest: str) -> str:
        return "%s/%s@%s" % (self.registry, self.repository, digest)

    def digest_of(self, tag: str) -> str | None:
        """The digest tagged `tag`, None when there is no such tag; any other error raises."""
        run = subprocess.run(["aws", "ecr", "describe-images", "--repository-name", self.repository, "--image-ids",
                              "imageTag=" + tag, "--query", "imageDetails[0].imageDigest", "--output", "text"],
                             capture_output=True, text=True)
        if run.returncode == 0:
            return run.stdout.strip()
        if "ImageNotFoundException" in run.stderr:
            return None
        sys.stderr.write(run.stderr)
        raise subprocess.CalledProcessError(run.returncode, "aws ecr describe-images")

    def manifest(self, digest: str) -> tuple[str, str]:
        answer = json.loads(self._aws("ecr", "batch-get-image", "--repository-name", self.repository, "--image-ids",
                                      "imageDigest=" + digest, "--accepted-media-types", *MANIFEST_TYPES,
                                      "--output", "json"))
        image = (answer.get("images") or [None])[0]
        if not image:
            raise Refused("ECR returned no manifest for %s (%s)" % (digest, answer.get("failures")))
        return image["imageManifest"], image.get("imageManifestMediaType") or json.loads(image["imageManifest"]).get("mediaType", "")

    def labels(self, digest: str) -> dict:
        text, media = self.manifest(digest)
        doc = json.loads(text)
        if media in INDEX_TYPES or doc.get("manifests"):
            doc = json.loads(self.manifest(platform_manifest(doc))[0])
        config = doc["config"]["digest"]
        url = self._aws("ecr", "get-download-url-for-layer", "--repository-name", self.repository, "--layer-digest",
                        config, "--query", "downloadUrl", "--output", "text").strip()
        with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310 - ECR's pre-signed https URL
            return (json.load(answer).get("config") or {}).get("Labels") or {}

    def verify(self, digest: str, key: str) -> str:
        """'' when the signature verifies against `key`, else cosign's last line."""
        run = subprocess.run(["cosign", "verify", "--experimental-oci11", "--insecure-ignore-tlog=true", "--key", key,
                              self.ref(digest)], capture_output=True, text=True)
        return "" if run.returncode == 0 else ((run.stderr.strip().splitlines() or ["cosign verify failed"])[-1])

    def put_tag(self, digest: str, tag: str) -> None:
        text, media = self.manifest(digest)
        self._aws("ecr", "put-image", "--repository-name", self.repository, "--image-tag", tag, "--image-manifest",
                  text, "--image-manifest-media-type", media, "--image-digest", digest)

    def ssm(self, *args: str) -> str:
        return self._aws("ssm", *args)


def check(reg, digest: str, tree: str, key: str) -> str:
    """The image's commit tag when `digest` is the signed build of `tree`; Refused otherwise."""
    if not DIGEST.match(digest or ""):
        raise Refused("digest %r is not sha256:<64 hex>" % digest)
    problem = reg.verify(digest, key)
    if problem:
        raise Refused("its signature does not verify against the release key (%s)" % problem)
    labels = reg.labels(digest)
    problem = identity_problem(labels, tree)
    if problem:
        raise Refused(problem)
    return commit_tag(labels[REVISION_LABEL])


def lookup(reg, tree: str, key: str, release_commit: str) -> dict:
    out = {"registry": reg.registry, "tree": tree}
    digest = reg.digest_of("tree-" + tree)
    if not digest:
        return {**out, "found": "false", "commit": release_commit,
                "reason": "no image tree-%s in ECR (the dev build did not push this tree)" % tree}
    try:
        commit = check(reg, digest, tree, key)
    except Refused as why:
        return {**out, "found": "false", "commit": release_commit, "reason": "tree-%s (%s): %s" % (tree, digest, why)}
    return {**out, "found": "true", "digest": digest, "image-ref": reg.ref(digest), "commit": commit, "reason": ""}


def tag_tree(reg, digest: str, tree: str, key: str) -> dict:
    """tree-<tree> on `digest`, or the verified image another run put there; `digest` in the answer is the one to use."""
    answer = lambda d, commit, tagged: {"digest": d, "commit": commit, "tagged": tagged,  # noqa: E731
                                        "image-ref": reg.ref(d), "registry": reg.registry}
    commit = check(reg, digest, tree, key)
    tag = "tree-" + tree
    existing = reg.digest_of(tag)
    if not existing:
        try:
            reg.put_tag(digest, tag)
            return answer(digest, commit, "put")
        except subprocess.CalledProcessError as why:
            existing = reg.digest_of(tag)   # another run may have tagged since the read above
            if not existing:
                sys.stderr.write(why.stderr or "")
                raise
    if existing == digest:
        return answer(digest, commit, "keep")
    try:
        theirs = check(reg, existing, tree, key)
    except Refused as why:
        print("::notice::%s stays on %s, which is not usable: %s. This run uses the image it built, %s; no tree- tag names it, so a release of this tree builds again."
              % (tag, existing, why, digest))
        return answer(digest, commit, "none")
    print("::notice::Another run tagged %s first (%s): that image is verified and used." % (tag, existing))
    return answer(existing, theirs, "other")


def promote(reg, digest: str, tree: str, key: str, environment: str, image: str) -> dict:
    commit = check(reg, digest, tree, key)
    action = tag_decision(reg.digest_of(commit), digest, commit)
    if action == "put":
        reg.put_tag(digest, commit)
    prefix = "/onepeek/%s/release/%s/" % (environment, image)
    reg.ssm("put-parameter", "--name", prefix + "digest", "--type", "String", "--overwrite", "--value", digest)
    reg.ssm("put-parameter", "--name", prefix + "commit", "--type", "String", "--overwrite", "--value", commit)
    return {"digest": digest, "commit": commit, "tagged": action, "image-ref": reg.ref(digest), "registry": reg.registry}


def recorded(reg, key: str, environment: str, image: str) -> dict:
    prefix = "/onepeek/%s/release/%s/" % (environment, image)
    read = lambda what: reg.ssm("get-parameter", "--name", prefix + what, "--query", "Parameter.Value",  # noqa: E731
                                "--output", "text").strip()
    digest, commit = read("digest"), read("commit")
    problem = reg.verify(digest, key)
    if problem:
        raise Refused("the recorded %s does not verify against the release key (%s)" % (digest, problem))
    return {"found": "true", "digest": digest, "commit": commit, "image-ref": reg.ref(digest),
            "registry": reg.registry, "reason": ""}


def main(argv: list[str] | None = None, registry_type=Registry) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("lookup", "tag", "promote", "recorded"))
    ap.add_argument("--name", required=True)
    ap.add_argument("--image", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--tree", default="")
    ap.add_argument("--digest", default="")
    ap.add_argument("--release-commit", default="")
    ap.add_argument("--environment", default="")
    args = ap.parse_args(argv)
    if args.mode != "recorded" and not TREE.match(args.tree):
        print("::error::--tree %r is not a 40 hex tree sha." % args.tree)
        return 1
    reg = registry_type(args.name, args.image)
    try:
        if args.mode == "lookup":
            values = lookup(reg, args.tree, args.key, args.release_commit)
        elif args.mode == "tag":
            values = tag_tree(reg, args.digest, args.tree, args.key)
        elif args.mode == "promote":
            values = promote(reg, args.digest, args.tree, args.key, args.environment, args.image)
        else:
            values = recorded(reg, args.key, args.environment, args.image)
    except Refused as why:
        print("::error::%s %s is refused: %s." % (args.image, args.digest or "image", why))
        return 1
    emit(values)
    return 0


if __name__ == "__main__":
    sys.exit(main())
