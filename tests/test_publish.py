import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import publish
from tests.check_publish import (
    build_synthetic_oci_layout,
    core_lock,
    invalid_core_locks,
    sha256_bytes,
    write_oci_index,
    write_synthetic_manifest,
)


class PublishTests(unittest.TestCase):
    core_sha = "a" * 40
    commit_sha = "1" * 40

    def setUp(self):
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.oci = self.work_dir / "oci"
        build_synthetic_oci_layout(self.oci, commit_sha=self.commit_sha)
        self.index = self.oci / "index.json"
        self.latest = json.loads(self.index.read_bytes())["manifests"][0]
        self.args = publish.build_parser().parse_args([])
        self.args.oci_dir = self.oci
        self.args.commit_sha = self.commit_sha
        self.args.git_remote = str(self.work_dir / "upstream.git")
        self.args.flake_lock = self.work_dir / "flake.lock"
        self.args.flake_lock.write_text(json.dumps(core_lock(self.core_sha)))
        self.args.action_sha = self.core_sha
        self.remote = [
            self.enterContext(patch.object(publish, name, return_value=value))
            for name, value in (
                ("inspect_remote_digest", None),
                ("copy_preserving_digest", self.latest["digest"]),
                ("query_remote_branch_sha", self.commit_sha),
            )
        ]
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=""))
        self.enterContext(redirect_stdout(io.StringIO()))

    def assert_rejected(self, message):
        with self.assertRaisesRegex(publish.PublishError, message):
            publish.publish(self.args)
        for operation in self.remote:
            operation.assert_not_called()

    def test_invalid_index(self):
        self.index.unlink()
        self.assert_rejected("Missing index.json")
        for raw, error in (
            (b"{", "Cannot read"),
            (b"[]", "Expected a JSON object"),
            (b'{"manifests":[]}', "non-empty manifests list"),
        ):
            with self.subTest(raw=raw):
                self.index.write_bytes(raw)
                self.assert_rejected(error)

    def test_invalid_descriptors(self):
        latest = self.latest
        untagged = {"digest": latest["digest"]}
        other = write_synthetic_manifest(
            self.oci, commit_sha=self.commit_sha, marker="other"
        )
        for descriptors, error in (
            ([latest, None], "Invalid manifest descriptor"),
            (
                [latest, {"digest": "sha256:../../etc/passwd"}],
                "Invalid manifest digest",
            ),
            ([latest, {**untagged, "annotations": []}], "Invalid manifest annotations"),
            ([untagged], "Expected exactly one latest manifest descriptor"),
            ([latest, latest], "Duplicate latest manifest descriptor"),
            ([latest, other], "Duplicate latest manifest descriptor"),
            (
                [latest, {"digest": other["digest"]}],
                "Expected a single manifest digest",
            ),
        ):
            with self.subTest(descriptors=descriptors):
                write_oci_index(self.oci, descriptors)
                self.assert_rejected(error)

    def test_missing_or_corrupt_blob(self):
        blob = self.oci / "blobs/sha256" / ("a" * 64)
        write_oci_index(self.oci, [self.latest, {"digest": "sha256:" + blob.name}])
        self.assert_rejected("Missing manifest blob")
        blob.write_bytes(b"corrupt")
        self.assert_rejected("manifest digest mismatch")

    def test_shared_manifest_digest(self):
        digest = self.latest["digest"]
        stable = {"org.opencontainers.image.ref.name": "stable"}
        write_oci_index(
            self.oci,
            [
                {"digest": digest, "annotations": stable},
                self.latest,
                {"digest": digest},
            ],
        )
        self.assertEqual(publish.publish(self.args)["localDigests"], {"latest": digest})

    def test_invalid_config_digest(self):
        blobs = self.oci / "blobs/sha256"
        manifest = json.loads(
            (blobs / self.latest["digest"].split(":")[1]).read_bytes()
        )
        manifest["config"]["digest"] = "sha256:../../etc/passwd"
        raw = json.dumps(manifest).encode()
        digest = sha256_bytes(raw)
        (blobs / digest.split(":")[1]).write_bytes(raw)
        write_oci_index(self.oci, [{**self.latest, "digest": digest, "size": len(raw)}])
        self.assert_rejected("Unsupported config digest")

    def test_action_pins(self):
        self.args.authfile = self.work_dir / "auth.json"
        self.args.authfile.write_text("{}")
        for preflight in (True, False):
            self.args.preflight_only = preflight
            for sha, error in (
                ("abc123", "--action-sha must be"),
                (" ", "--action-sha must be"),
                ("b" * 40, "does not match locked core commit"),
            ):
                with self.subTest(preflight=preflight, sha=sha):
                    self.args.action_sha = sha
                    self.assert_rejected(error)

        self.args.action_sha = self.core_sha
        for path in invalid_core_locks(self.work_dir):
            self.args.flake_lock = path
            for preflight in (True, False):
                with self.subTest(preflight=preflight, lock=path.name):
                    self.args.preflight_only = preflight
                    self.assert_rejected("valid locked core revision")

    def test_preflight_receipts(self):
        self.args.preflight_only = True
        self.args.authfile = self.work_dir / "auth.json"
        self.args.authfile.write_text("{}")
        expected = {"preflight": "ok", "registry": "ghcr.io"}
        self.assertEqual(
            publish.publish(self.args),
            dict(expected, coreSha=self.core_sha, actionSha=self.core_sha),
        )
        self.args.action_sha = ""
        self.assertEqual(publish.publish(self.args), expected)

    def test_local_publish_without_lock(self):
        self.args.action_sha = ""
        self.args.flake_lock = self.work_dir / "missing.lock"
        receipt = publish.publish(self.args)
        self.assertEqual(receipt["coreSha"], "unknown")
        self.assertEqual(receipt["actionSha"], "")

    def test_core_follows_nested_paths_from_root(self):
        lock = {
            "version": 7,
            "root": "project",
            "nodes": {
                "project": {
                    "inputs": {
                        "core": ["infra", "shared", "pin"],
                        "infra": "infra-node",
                        "vendor": ["source"],
                        "source": "source-node",
                    }
                },
                "infra-node": {"inputs": {"shared": ["vendor"]}},
                "source-node": {"inputs": {"pin": "core-pin"}},
                "core-pin": {"locked": {"rev": self.core_sha}},
            },
        }
        self.args.flake_lock.write_text(json.dumps(lock))
        receipt = publish.publish(self.args)
        self.assertEqual(receipt["coreSha"], self.core_sha)
        self.assertEqual(receipt["actionSha"], self.core_sha)

    def test_core_follows_chain_is_bounded(self):
        lock = core_lock(self.core_sha)
        inputs = lock["nodes"]["root"]["inputs"]
        for index in range(publish.MAX_LOCK_INPUT_HOPS):
            alias = f"alias-{index}"
            inputs[alias] = inputs["core"]
            inputs["core"] = [alias]
        self.args.flake_lock.write_text(json.dumps(lock))
        self.assert_rejected("valid locked core revision")
