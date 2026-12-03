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
)


class PublishActionShaTests(unittest.TestCase):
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
