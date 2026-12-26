#!/usr/bin/env python3
"""Drive offline VS Code Stable to attach to :latest Dev Container and verify integrated terminal."""

import json
import os
import re
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def import_user_systemd_env() -> None:
    out = subprocess.run(
        ["systemctl", "--user", "show-environment"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key in {
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "SWAYSOCK",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_TYPE",
        }:
            os.environ[key] = val
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


def lifecycle_status(container_id: str) -> dict[str, str]:
    res = subprocess.run(
        ["docker", "exec", container_id, "devcontainer-task-runner", "status"],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    phases = dict(line.split("\t", 1) for line in res.stdout.splitlines())
    if not {"postCreate", "postStart"} <= phases.keys():
        raise ValueError(f"incomplete lifecycle status: {res.stdout[:256]!r}")
    return phases


def phase_blocker(phases: dict[str, str]) -> str | None:
    if "failed" in phases.values():
        return "phase failed"
    if phases["postCreate"] != "done" or phases["postStart"] != "done":
        return "phases unfinished"
    return None


def runner_blocker(container_id: str) -> str | None:
    runner = subprocess.run(
        ["docker", "exec", container_id, "pgrep", "-f", "devcontainer-task-runner"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if runner.returncode == 1 and not runner.stderr.strip():
        return None
    runner.check_returncode()
    return f"runner process did not exit (PIDs={runner.stdout.strip()[:128]!r})"


def wait_for_lifecycle_tasks(container_id: str, timeout: int = 180) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    last = {}
    reason = "no status received"
    confirming = False
    # A first success just before the deadline still gets its stability check.
    while confirming or time.monotonic() < deadline:
        try:
            last = lifecycle_status(container_id)
            reason = phase_blocker(last) or runner_blocker(container_id)
            if confirming and reason is None:
                # The runner can publish a failure between the status read and exit.
                last = lifecycle_status(container_id)
                reason = phase_blocker(last)
                if reason is None:
                    return last
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            stderr = (getattr(exc, "stderr", None) or "")[-256:]
            reason = f"status query failed: {exc} (stderr={stderr!r})"
        confirming = reason is None
        time.sleep(1.5 if confirming else 1.0)
    raise AssertionError(
        f"Lifecycle timeout after {timeout}s: {reason}, last status={last!r}"
    )


def focused_foot_id(node: dict) -> int | None:
    if not isinstance(node, dict):
        return None
    if (
        node.get("app_id") == "foot"
        and node.get("visible") is True
        and node.get("focused") is True
        and type(node.get("id")) is int
    ):
        return node["id"]
    for branch in ("nodes", "floating_nodes"):
        for child in node.get(branch, []):
            window_id = focused_foot_id(child)
            if window_id is not None:
                return window_id
    return None


def wait_for_foot(read_tree, read_log, timeout: int = 60) -> str:
    deadline = time.monotonic() + timeout
    target = None
    confirming = False
    reason = "no Sway tree received"
    evidence = ""
    while confirming or time.monotonic() < deadline:
        rc, tree = read_tree()
        evidence = read_log()
        if "foot exit=" in evidence:
            raise AssertionError(f"foot exited before screenshot:\n{evidence}")

        current = None
        if rc:
            detail = tree.strip()[-256:] or "see VM serial log for stderr"
            reason = f"swaymsg failed (exit {rc}): {detail}"
        else:
            try:
                current = focused_foot_id(json.loads(tree))
                reason = "foot window not visible and focused"
            except ValueError as exc:
                reason = f"invalid Sway tree: {exc}"
        if target is None:
            target = current
        if current is not None and current != target:
            reason = f"foot window changed from {target} to {current}"
        ready = current is not None and current == target
        if confirming and ready:
            return tree
        confirming = ready
        time.sleep(1.5 if confirming else 1.0)
    raise AssertionError(
        f"foot timeout after {timeout}s: {reason}\n{evidence or 'no launcher log observed'}"
    )


def kill_existing_terminals(page) -> None:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    term_regex = re.compile(r"^Terminal \d+\b")
    workbench = page.locator(".monaco-workbench")
    palette = page.locator(".quick-input-widget input.input")
    command_row = page.locator(
        ".quick-input-list .monaco-list-row",
        has_text="Terminal: Kill All Terminals",
    ).first

    def visible_term_count() -> int:
        boxes = page.get_by_role("textbox", name=term_regex)
        visible = 0
        for idx in range(boxes.count()):
            with suppress(PlaywrightError):
                if boxes.nth(idx).is_visible():
                    visible += 1
        if visible > 0:
            return visible
        areas = page.locator(".xterm-helper-textarea")
        for idx in range(areas.count()):
            with suppress(PlaywrightError):
                if areas.nth(idx).is_visible():
                    visible += 1
        return visible

    if visible_term_count() == 0:
        return

    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        if visible_term_count() == 0:
            break
        try:
            if not palette.is_visible():
                workbench.click(position={"x": 8, "y": 8}, timeout=3000)
                page.keyboard.press("F1")
                palette.wait_for(state="visible", timeout=3000)
            palette.fill(">", timeout=2000)
            palette.fill(">Terminal: Kill All Terminals", timeout=3000)
            command_row.wait_for(state="visible", timeout=3000)
            command_row.click(timeout=3000, no_wait_after=True)
            for _ in range(10):
                if visible_term_count() == 0:
                    return
                kill_btn = page.get_by_role("button", name="Kill Terminal")
                if kill_btn.count() > 0 and kill_btn.first.is_visible():
                    with suppress(PlaywrightError):
                        kill_btn.first.click(timeout=1500)
                time.sleep(0.4)
        except PlaywrightError as exc:
            if not isinstance(exc, PlaywrightTimeoutError) and not any(
                msg in str(exc)
                for msg in (
                    "Execution context was destroyed",
                    "Element is not attached to the DOM",
                )
            ):
                raise
            with suppress(PlaywrightError):
                page.keyboard.press("Escape")
            time.sleep(0.3)

    with suppress(PlaywrightError):
        if palette.is_visible():
            page.keyboard.press("Escape")
    if visible_term_count() > 0:
        raise AssertionError("Timed out closing lifecycle task terminals")


def execute_in_integrated_terminal(
    page,
    command: str,
    started_file: Path,
    error_file: Path,
    report_file: Path,
    *,
    timeout: int = 120,
) -> dict:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import expect

    def failure(message: str) -> AssertionError:
        if error_file.exists():
            detail = error_file.read_text(encoding="utf-8", errors="replace")[
                -2048:
            ].strip()
            detail = detail.removesuffix(message).rstrip()
            if detail:
                message = "\n".join(detail.splitlines()[-12:] + [message])
        return AssertionError(message)

    for path in (started_file, error_file, report_file):
        path.unlink(missing_ok=True)
    workbench = page.locator(".monaco-workbench")
    term_regex = re.compile(r"^Terminal \d+\b")
    open_deadline = time.monotonic() + 60.0
    while True:
        with suppress(PlaywrightError):
            if page.get_by_role("textbox", name=term_regex).last.is_visible():
                break
        if time.monotonic() >= open_deadline:
            raise failure("Integrated terminal did not become visible within 60s")
        with suppress(PlaywrightError):
            workbench.click(position={"x": 8, "y": 8}, timeout=3000)
            page.keyboard.press("Control+Shift+Backquote")
            page.get_by_role("textbox", name=term_regex).last.wait_for(
                state="visible",
                timeout=8000,
            )
            break
        time.sleep(0.5)

    deadline = time.monotonic() + timeout
    next_send = 0.0
    while True:
        if report_file.exists():
            try:
                report = json.loads(report_file.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise failure(f"Invalid terminal report: {exc}") from exc
            if isinstance(report, dict):
                if (
                    report.get("status") == "ok"
                    and {"user", "uid", "cwd"} <= report.keys()
                    and isinstance(report.get("guiStatus"), dict)
                ):
                    return report
                if report.get("status") == "failed":
                    check, code = report.get("check"), report.get("exitCode")
                    if (
                        isinstance(check, str)
                        and check
                        and type(code) is int
                        and 1 <= code <= 255
                    ):
                        raise failure(f"Terminal check {check} failed (exit {code})")
            raise failure("Invalid terminal report format")
        if time.monotonic() >= deadline:
            break
        if not started_file.exists() and time.monotonic() >= next_send:
            with suppress(PlaywrightError):
                box = page.get_by_role("textbox", name=term_regex).last
                box.click(timeout=3000)
                box.focus(timeout=3000)
                expect(box).to_be_focused(timeout=5000)
                page.keyboard.type(f"\n{command}\n", delay=15)
                next_send = time.monotonic() + 5.0
                time.sleep(0.5)
                continue
            next_send = time.monotonic() + 1.0
        time.sleep(0.5)
    if not started_file.exists():
        raise failure(f"Terminal verification did not start within {timeout}s")
    check = started_file.read_text(encoding="utf-8", errors="replace").strip()
    raise failure(
        f"Terminal verification started but did not finish within {timeout}s (last check: {check})"
    )


def main() -> int:
    from playwright.sync_api import sync_playwright
    from vscode_cdp import reopen_in_devcontainer, vscode_electron_session, wait_for

    workspace = Path(sys.argv[1]).resolve()
    state_dir = Path(sys.argv[2]).resolve()
    verify_script = Path(sys.argv[3]).resolve()
    artifacts_dir = state_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    import_user_systemd_env()
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
    wayland_sock = (
        Path(wayland_display)
        if wayland_display.startswith("/")
        else Path(os.environ["XDG_RUNTIME_DIR"]) / wayland_display
    )
    assert wayland_display and wayland_sock.is_socket(), (
        f"Host Wayland socket unavailable: WAYLAND_DISPLAY={wayland_display!r}, sock={wayland_sock}"
    )

    session_state = {}

    def on_phase(name, **details):
        session_state.update(details, phase=name)
        if name not in ("closing", "closed"):
            print(f"VS Code phase: {name}", flush=True)

    with (
        sync_playwright() as playwright,
        vscode_electron_session(
            playwright,
            [
                "code",
                "--wait",
                "--new-window",
                "--skip-welcome",
                "--skip-release-notes",
                "--disable-workspace-trust",
                "--disable-telemetry",
                "--disable-updates",
                "--password-store=basic",
                "--enable-features=UseOzonePlatform",
                "--ozone-platform=wayland",
                "--disable-gpu",
                str(workspace),
            ],
            port=9223,
            artifacts_dir=artifacts_dir,
            name="vscode",
            state_dict=session_state,
            on_phase=on_phase,
        ) as page,
    ):
        page.locator(".monaco-workbench").wait_for(timeout=60000)
        on_phase("reopen")
        container_id = reopen_in_devcontainer(
            page,
            workspace,
            expected_host_label="Dev Container",
            timeout=300,
        )
        on_phase("lifecycle")
        tasks_state = wait_for_lifecycle_tasks(container_id, timeout=180)
        on_phase("terminal")
        subprocess.run(
            [
                "docker",
                "cp",
                str(verify_script),
                f"{container_id}:/tmp/verify-in-terminal.sh",
            ],
            check=True,
            timeout=30,
        )
        kill_existing_terminals(page)

        started_path = workspace / ".terminal-started"
        error_path = workspace / ".terminal-error.log"
        report_path = workspace / ".terminal-report.json"
        report = execute_in_integrated_terminal(
            page,
            "bash /tmp/verify-in-terminal.sh",
            started_path,
            error_path,
            report_path,
            timeout=120,
        )
        report["containerId"] = container_id
        report["lifecycleTasks"] = tasks_state

        ready_tmp = state_dir / "session-ready.json.tmp"
        ready_file = state_dir / "session-ready.json"
        ready_tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        ready_tmp.replace(ready_file)

        close_signal = state_dir / "close-vscode"
        wait_for(
            lambda: close_signal.exists(),
            "host Wayland foot window & screenshot completion",
            timeout=240,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
