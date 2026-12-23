"""Replay Docker and Sway observations with a controlled monotonic clock."""

import json
import subprocess
import unittest
from itertools import chain, repeat
from unittest.mock import patch

from tests.vm import editor_session as editor


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def observations(*values):
    return chain(values, repeat(values[-1]))


DONE = "postCreate\tdone\npostStart\tdone\n"
EXITED = subprocess.CompletedProcess(["pgrep"], 1, "", "")


def tree(**changes):
    foot = {"id": 42, "app_id": "foot", "focused": True, "visible": True}
    return json.dumps({"nodes": [{"floating_nodes": [foot | changes]}]})


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(editor, "time", self.clock))

    def lifecycle(self, *statuses, runners=(EXITED,), timeout=5):
        status = observations(*statuses)
        runner = observations(*runners)

        def docker(command, **kwargs):
            if command[3] == "pgrep":
                return next(runner)
            output = next(status)
            if isinstance(output, Exception):
                raise output
            return subprocess.CompletedProcess(command, 0, output, "")

        with patch.object(subprocess, "run", docker):
            return editor.wait_for_lifecycle_tasks("container", timeout=timeout)

    def test_phase_regresses_after_first_success(self):
        with self.assertRaisesRegex(AssertionError, "phases unfinished.*pending"):
            self.lifecycle(DONE, "postCreate\tpending\npostStart\tdone\n")

    def test_failed_phase_can_recover_and_settle_again(self):
        result = self.lifecycle(DONE, "postCreate\tdone\npostStart\tfailed\n", DONE)
        self.assertEqual(result, {"postCreate": "done", "postStart": "done"})
        self.assertGreaterEqual(self.clock.now, 4.0)

    def test_persistent_phase_failure_reports_the_phase(self):
        with self.assertRaisesRegex(AssertionError, "phase failed.*postStart.*failed"):
            self.lifecycle("postCreate\tdone\npostStart\tfailed\n")

    def test_late_success_still_gets_confirmation(self):
        result = self.lifecycle(
            "postCreate\tdone\npostStart\tpending\n", DONE, timeout=2
        )
        self.assertEqual(result["postStart"], "done")
        self.assertGreaterEqual(self.clock.now, 2.5)

    def test_persistent_status_error(self):
        error = subprocess.CalledProcessError(1, ["docker"], stderr="container stopped")
        with self.assertRaisesRegex(
            AssertionError, "status query failed.*container stopped"
        ):
            self.lifecycle(DONE, error)

    def test_runner_returns_during_confirmation(self):
        running = subprocess.CompletedProcess(["pgrep"], 0, "123\n", "")
        with self.assertRaisesRegex(AssertionError, "runner process did not exit.*123"):
            self.lifecycle(DONE, runners=(EXITED, running))

    def test_runner_writes_failure_before_exiting_during_confirmation(self):
        status = DONE

        def docker(command, **kwargs):
            nonlocal status
            if command[3] == "pgrep":
                if self.clock.now >= 1.5:
                    status = "postCreate\tdone\npostStart\tfailed\n"
                return EXITED
            return subprocess.CompletedProcess(command, 0, status, "")

        with (
            patch.object(subprocess, "run", docker),
            self.assertRaisesRegex(AssertionError, "phase failed.*postStart.*failed"),
        ):
            editor.wait_for_lifecycle_tasks("container", timeout=5)

    def test_pgrep_error_is_not_a_clean_exit(self):
        error = subprocess.CompletedProcess(["pgrep"], 1, "", "cannot read proc")
        with self.assertRaisesRegex(
            AssertionError, "status query failed.*cannot read proc"
        ):
            self.lifecycle(DONE, runners=(error,))

    def foot(self, *trees, logs=("starting foot",)):
        snapshots = observations(*trees)
        evidence = observations(*logs)
        return editor.wait_for_foot(
            lambda: (0, next(snapshots)), lambda: next(evidence), timeout=6
        )

    def test_focus_can_recover_and_returns_confirming_tree(self):
        final = tree(name="ready")
        result = self.foot(tree(), tree(focused=False), tree(), final)
        self.assertEqual(result, final)
        self.assertGreaterEqual(self.clock.now, 4.0)

    def test_foot_must_stay_visible_and_focused(self):
        for change in (
            {"focused": False},
            {"visible": False},
            {"app_id": "code"},
            {"id": None},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(AssertionError, "not visible and focused"),
            ):
                self.foot(tree(), tree(**change))

    def test_replacement_window_cannot_confirm_the_original(self):
        with self.assertRaisesRegex(AssertionError, "window changed from 42 to 43"):
            self.foot(tree(), tree(id=43))

    def test_sway_failure_reports_the_exit_code(self):
        with self.assertRaisesRegex(AssertionError, "swaymsg failed.*exit 2"):
            editor.wait_for_foot(lambda: (2, ""), lambda: "starting foot", timeout=3)

    def test_exit_during_confirmation_takes_priority_over_tree(self):
        with self.assertRaisesRegex(AssertionError, "foot exit=7"):
            self.foot(tree(), logs=("starting foot", "foot exit=7"))
        self.assertEqual(self.clock.now, 1.5)
