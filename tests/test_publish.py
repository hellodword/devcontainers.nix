import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import publish
from tests.check_publish import (
    build_synthetic_oci_layout,
    core_lock,
    invalid_core_locks,
    sha256_bytes,
    write_oci_index,
    write_synthetic_manifest,
)


class PublishTestCase(unittest.TestCase):
    core_sha = "a" * 40
    commit_sha = "1" * 40

    def setUp(self):
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        oci_dir = self.work_dir / "oci"
        digests = build_synthetic_oci_layout(oci_dir, commit_sha=self.commit_sha)
        self.args = publish.build_parser().parse_args(
            [
                "--oci-dir",
                str(oci_dir),
                "--commit-sha",
                self.commit_sha,
                "--git-remote",
                str(self.work_dir / "upstream.git"),
                "--flake-lock",
                str(self.work_dir / "flake.lock"),
                "--action-sha",
                self.core_sha,
            ]
        )
        self.args.flake_lock.write_text(
            json.dumps(core_lock(self.core_sha)), encoding="utf-8"
        )
        self.inspect_remote = self.enterContext(
            patch.object(publish, "inspect_remote_digest", return_value=None)
        )
        self.enterContext(
            patch.object(
                publish, "copy_preserving_digest", return_value=digests["latest"]
            )
        )
        self.enterContext(
            patch.object(
                publish, "query_remote_branch_sha", return_value=self.commit_sha
            )
        )
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=""))
        self.enterContext(redirect_stdout(io.StringIO()))

    def assert_rejected(self, message):
        with self.assertRaisesRegex(publish.PublishError, message):
            publish.publish(self.args)
        self.inspect_remote.assert_not_called()


class LocalOciTests(PublishTestCase):
    def setUp(self):
        super().setUp()
        self.oci_dir = self.args.oci_dir
        self.index_path = self.oci_dir / "index.json"
        self.latest = json.loads(self.index_path.read_text(encoding="utf-8"))[
            "manifests"
        ][0]

    def assert_invalid_layout(self, message):
        with self.assertRaisesRegex(publish.PublishError, message):
            publish.parse_local_oci_digests(self.oci_dir)
        self.assert_rejected(message)

    def test_invalid_index(self):
        self.index_path.unlink()
        self.assert_invalid_layout("Missing index.json")
        for raw, error in (
            (b"{", "Cannot read"),
            (b"\xff", "Cannot read"),
            (b"[]", "Expected a JSON object"),
            (b"{}", "non-empty manifests list"),
            (b'{"manifests":[]}', "non-empty manifests list"),
            (b'{"manifests":{}}', "non-empty manifests list"),
        ):
            with self.subTest(raw=raw):
                self.index_path.write_bytes(raw)
                self.assert_invalid_layout(error)

    def test_unreadable_index(self):
        with (
            patch.object(Path, "read_text", side_effect=PermissionError),
            self.assertRaisesRegex(publish.PublishError, "Cannot read"),
        ):
            publish.parse_local_oci_digests(self.oci_dir)

    def test_invalid_extra_descriptor(self):
        for desc, error in (
            (None, "Invalid manifest descriptor"),
            ({}, "Invalid manifest digest"),
            (
                {"digest": self.latest["digest"], "annotations": []},
                "Invalid manifest annotations",
            ),
        ):
            with self.subTest(desc=desc):
                write_oci_index(self.oci_dir, [self.latest, desc])
                self.assert_invalid_layout(error)

    def test_invalid_manifest_digest(self):
        for digest in (
            123,
            "sha256:../../etc/passwd",
            "sha256:" + "A" * 64,
            "sha256:abc",
            self.latest["digest"] + "\n",
            "sha512:" + "a" * 64,
        ):
            with self.subTest(digest=digest):
                write_oci_index(self.oci_dir, [{**self.latest, "digest": digest}])
                self.assert_invalid_layout("Invalid manifest digest")
                write_oci_index(self.oci_dir, [self.latest, {"digest": digest}])
                self.assert_invalid_layout("Invalid manifest digest")

    def test_missing_or_corrupt_blob(self):
        blob = self.oci_dir / "blobs" / "sha256" / ("a" * 64)
        digest = "sha256:" + blob.name
        for manifests in (
            [{**self.latest, "digest": digest}],
            [self.latest, {"digest": digest}],
        ):
            with self.subTest(manifests=manifests):
                write_oci_index(self.oci_dir, manifests)
                self.assert_invalid_layout("Missing manifest blob")
                blob.mkdir()
                self.assert_invalid_layout("Missing manifest blob")
                blob.rmdir()
                blob.write_bytes(b"corrupt")
                self.assert_invalid_layout("manifest digest mismatch")
                blob.unlink()

    def test_missing_latest(self):
        write_oci_index(self.oci_dir, [{"digest": self.latest["digest"]}])
        self.assert_invalid_layout("Expected exactly one latest manifest descriptor")

    def test_duplicate_latest(self):
        other = write_synthetic_manifest(
            self.oci_dir, commit_sha=self.commit_sha, marker="other"
        )
        for desc in (self.latest, other):
            with self.subTest(digest=desc["digest"]):
                write_oci_index(self.oci_dir, [self.latest, desc])
                self.assert_invalid_layout("Duplicate latest manifest descriptor")

    def test_multiple_manifest_digests(self):
        other = write_synthetic_manifest(
            self.oci_dir, commit_sha=self.commit_sha, marker="other"
        )
        del other["annotations"]
        write_oci_index(self.oci_dir, [self.latest, other])
        self.assert_invalid_layout("Expected a single manifest digest")
        other["annotations"] = {"org.opencontainers.image.ref.name": "stable"}
        write_oci_index(self.oci_dir, [other, self.latest])
        self.assert_invalid_layout("Expected a single manifest digest")

    def test_shared_manifest_digest(self):
        digest = self.latest["digest"]
        for extra in (
            {"digest": digest},
            {"digest": digest, "annotations": None},
            {
                "digest": digest,
                "annotations": {"org.opencontainers.image.ref.name": "stable"},
            },
        ):
            with self.subTest(extra=extra):
                write_oci_index(self.oci_dir, [self.latest, extra])
                self.assertEqual(
                    publish.parse_local_oci_digests(self.oci_dir), {"latest": digest}
                )
                self.assertEqual(
                    publish.publish(self.args)["localDigests"], {"latest": digest}
                )

    def test_invalid_config_digest(self):
        blobs = self.oci_dir / "blobs" / "sha256"
        manifest = json.loads(
            (blobs / self.latest["digest"].split(":")[1]).read_bytes()
        )
        manifest["config"]["digest"] = "sha256:../../etc/passwd"
        raw = json.dumps(manifest).encode()
        digest = sha256_bytes(raw)
        (blobs / digest.split(":")[1]).write_bytes(raw)
        write_oci_index(
            self.oci_dir, [{**self.latest, "digest": digest, "size": len(raw)}]
        )
        self.assert_rejected("Unsupported config digest")


class PublishActionShaTests(PublishTestCase):
    def test_action_requires_valid_locked_core(self):
        for path in invalid_core_locks(self.work_dir):
            with self.subTest(lock=path.name):
                self.assertEqual(publish.read_locked_core_sha(path), "unknown")
                self.args.flake_lock = path
                self.assert_rejected("valid locked core revision")

    def test_unreadable_lock(self):
        self.args.flake_lock = Mock(wraps=self.args.flake_lock)
        self.args.flake_lock.read_text.side_effect = PermissionError
        self.assert_rejected("valid locked core revision")

    def test_invalid_action_sha(self):
        for action_sha in ("abc123", " "):
            with self.subTest(action_sha=action_sha):
                self.args.action_sha = action_sha
                self.assert_rejected("--action-sha must be")

    def test_mismatched_action_sha(self):
        self.args.action_sha = "b" * 40
        self.assert_rejected("does not match locked core commit")

    def test_matching_action_sha(self):
        receipt = publish.publish(self.args)
        self.assertEqual(receipt["coreSha"], self.core_sha)
        self.assertEqual(receipt["actionSha"], self.core_sha)

    def test_core_follows_another_input(self):
        lock = {
            "root": "project",
            "nodes": {
                "project": {"inputs": {"core": ["infra"], "infra": "core-pin"}},
                "core-pin": {"locked": {"rev": self.core_sha}},
            },
        }
        self.args.flake_lock.write_text(json.dumps(lock), encoding="utf-8")
        self.assertEqual(
            publish.read_locked_core_sha(self.args.flake_lock), self.core_sha
        )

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
        self.args.flake_lock.write_text(json.dumps(lock), encoding="utf-8")
        self.assertEqual(publish.publish(self.args)["coreSha"], self.core_sha)

    def test_core_follows_chain_is_bounded(self):
        lock = core_lock(self.core_sha)
        inputs = lock["nodes"]["root"]["inputs"]
        for index in range(publish.MAX_LOCK_INPUT_HOPS):
            alias = f"alias-{index}"
            inputs[alias] = inputs["core"]
            inputs["core"] = [alias]
        self.args.flake_lock.write_text(json.dumps(lock), encoding="utf-8")
        self.assertEqual(publish.read_locked_core_sha(self.args.flake_lock), "unknown")

    def test_local_publish_without_lock(self):
        self.args.action_sha = ""
        self.args.flake_lock = self.work_dir / "missing.lock"
        receipt = publish.publish(self.args)
        self.assertEqual(receipt["coreSha"], "unknown")
        self.assertEqual(receipt["actionSha"], "")

    def _preflight_args(self, *extra: str):
        authfile = self.work_dir / "auth.json"
        authfile.write_text("{}\n", encoding="utf-8")
        return publish.build_parser().parse_args(
            [
                "--registry",
                "ghcr.io",
                "--authfile",
                str(authfile),
                "--preflight-only",
                "--flake-lock",
                str(self.args.flake_lock),
                *extra,
            ]
        )

    def test_preflight_matching_action_sha(self):
        args = self._preflight_args("--action-sha", self.core_sha)
        receipt = publish.publish(args)
        self.assertEqual(
            receipt,
            {
                "preflight": "ok",
                "registry": "ghcr.io",
                "coreSha": self.core_sha,
                "actionSha": self.core_sha,
            },
        )

    def test_preflight_mismatched_action_sha(self):
        args = self._preflight_args("--action-sha", "b" * 40)
        with self.assertRaisesRegex(
            publish.PublishError, "does not match locked core commit"
        ):
            publish.publish(args)

    def test_preflight_invalid_action_sha(self):
        for action_sha in ("abc123", " "):
            with self.subTest(action_sha=action_sha):
                args = self._preflight_args("--action-sha", action_sha)
                with self.assertRaisesRegex(
                    publish.PublishError, "--action-sha must be"
                ):
                    publish.publish(args)

    def test_preflight_invalid_lock_with_action_sha(self):
        for path in invalid_core_locks(self.work_dir):
            with self.subTest(lock=path.name):
                args = self._preflight_args("--action-sha", self.core_sha)
                args.flake_lock = path
                with self.assertRaisesRegex(
                    publish.PublishError, "valid locked core revision"
                ):
                    publish.publish(args)

    def test_preflight_without_action_sha_omits_sha_fields(self):
        args = self._preflight_args()
        receipt = publish.publish(args)
        self.assertEqual(receipt, {"preflight": "ok", "registry": "ghcr.io"})
