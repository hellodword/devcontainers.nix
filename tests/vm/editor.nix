# Workflow 2: Fully offline VS Code Stable Dev Container session (:latest) and native Wayland window forwarding.
{
  pkgs,
  core,
  images,
}:
let
  playwrightPython = pkgs.python3.withPackages (p: [ p.playwright ]);

  terminalVerifySh = pkgs.writeText "verify-in-terminal.sh" ''
    set -euo pipefail
    started=/workspaces/workspace/.terminal-started
    report=/workspaces/workspace/.terminal-report.json
    check=setup
    detail=

    # Check names are fixed JSON-safe literals. Reporting must work even if Python or jq failed.
    on_exit() {
      local rc=$?
      if (( rc != 0 )); then
        printf '%s\nTerminal check %s failed (exit %d)\n' "$detail" "$check" "$rc" >&2
        if printf '{"status":"failed","check":"%s","exitCode":%d}\n' "$check" "$rc" > "$report.tmp"; then
          mv -f "$report.tmp" "$report" || exit "$rc"
        fi
      fi
      exit "$rc"
    }
    trap on_exit EXIT
    exec >/workspaces/workspace/.terminal-error.log 2>&1

    start_check() {
      check=$1
      detail="''${2:-}"
      printf '%s\n' "$check" > "$started.tmp"
      mv -f "$started.tmp" "$started"
    }

    expect_equal() {
      if [[ "$1" != "$2" ]]; then
        printf 'expected=%q actual=%q\n' "$1" "$2" >&2
        exit 1
      fi
    }

    start_check identity.user
    user_name="$(id -un)"
    expect_equal vscode "$user_name"
    start_check identity.uid
    uid_num="$(id -u)"
    expect_equal 1000 "$uid_num"
    start_check identity.gid
    gid_num="$(id -g)"
    expect_equal 1000 "$gid_num"
    start_check workspace.cwd
    cwd_path="$PWD"
    expect_equal /workspaces/workspace "$cwd_path"

    # .devcontainer must be mounted read-only.
    start_check workspace.devcontainer-read-only
    if touch /workspaces/workspace/.devcontainer/ro-write-probe 2>/dev/null; then
      echo ".devcontainer expected=read-only actual=writable" >&2
      exit 1
    fi
    if (printf '{}' > /workspaces/workspace/.devcontainer/devcontainer.json) 2>/dev/null; then
      echo ".devcontainer/devcontainer.json expected=read-only actual=writable" >&2
      exit 1
    fi

    # Outbound network must be completely unreachable.
    start_check network.external-ip
    if curl -sS --connect-timeout 2 http://1.1.1.1 >/dev/null 2>&1; then
      echo "http://1.1.1.1 expected=unreachable actual=reachable" >&2
      exit 1
    fi
    start_check network.marketplace
    if curl -sS --connect-timeout 2 https://marketplace.visualstudio.com >/dev/null 2>&1; then
      echo "https://marketplace.visualstudio.com expected=unreachable actual=reachable" >&2
      exit 1
    fi

    # Machine settings.json must be mode 0444 read-only and match expected keys.
    settings_file="/home/vscode/.vscode-server/data/Machine/settings.json"
    start_check settings.file "expected regular file: $settings_file"
    test -f "$settings_file"
    start_check settings.mode
    settings_mode="$(stat -c '%a' "$settings_file")"
    expect_equal 444 "$settings_mode"
    start_check settings.read-only
    if touch "$settings_file" 2>/dev/null; then
      echo "$settings_file expected=read-only actual=writable" >&2
      exit 1
    fi
    start_check settings.paths
    jq -e '
      def matches($key; $expected):
        .[$key] == $expected or error("\($key) expected=\($expected) actual=\(.[$key])");
      matches("rust-analyzer.server.path"; "/usr/bin/rust-analyzer") and matches("nix.serverPath"; "/usr/bin/nixd")
    ' "$settings_file" >/dev/null

    # All pre-installed offline extensions must be projected into VS Code server extension roots.
    start_check extensions.projection
    ext_count="$(python3 -c '
    import json, pathlib, sys
    expected = json.loads(sys.argv[1])
    for root in (
        "/home/vscode/.vscode-server/extensions",
        "/home/vscode/.vscode-server-insiders/extensions",
        "/home/vscode/.vscode-remote/extensions",
    ):
        target = pathlib.Path(root)
        for store_dir in expected:
            src = pathlib.Path(store_dir)
            dest = target / src.name
            assert dest.is_symlink(), f"Missing projected symlink: {dest}"
            assert dest.resolve() == src.resolve(), f"{dest} expected={src.resolve()} actual={dest.resolve()}"
            assert (dest / "package.json").is_file(), f"Missing package.json in {dest}"
    print(len(expected))
    ' ${pkgs.lib.escapeShellArg (builtins.toJSON images.editor.extensionStorePaths)})"

    # Representative built-in language tools.
    start_check rust-analyzer.version
    ra_ver="$(rust-analyzer --version)"
    start_check rustc.version
    rustc_ver="$(rustc --version)"
    start_check rustc.nightly "expected=nightly actual=$rustc_ver"
    grep -Fiq nightly <<<"$rustc_ver"
    start_check ruff.check
    ruff check /workspaces/workspace/app.py
    start_check nixfmt.check
    nixfmt --check /workspaces/workspace/sample.nix
    start_check go.version
    go_ver="$(go version)"
    start_check tsc.version
    tsc_ver="$(tsc --version)"

    # Native Wayland forwarding status and host Sway protocol inspection.
    start_check wayland.status
    gui_status="$(devcontainer-gui-env status)"
    start_check wayland.backend "expected=backend=wayland actual=$gui_status"
    grep -Fq "backend=wayland" <<<"$gui_status"
    start_check wayland.socket "expected=wayland_socket_valid=1 actual=$gui_status"
    grep -Fq "wayland_socket_valid=1" <<<"$gui_status"

    start_check wayland.info
    wl_info="$(wayland-info)"
    start_check wayland.wl_compositor
    grep -Fq "wl_compositor" <<<"$wl_info"
    start_check wayland.xdg_wm_base
    grep -Fq "xdg_wm_base" <<<"$wl_info"

    start_check report.write
    python3 - \
      "$user_name" "$uid_num" "$gid_num" "$cwd_path" "$ext_count" \
      "$ra_ver" "$rustc_ver" "$go_ver" "$tsc_ver" "$gui_status" <<'PY' > "$report.tmp"
    import json, sys
    (
        user_name,
        uid_num,
        gid_num,
        cwd_path,
        ext_count,
        ra_ver,
        rustc_ver,
        go_ver,
        tsc_ver,
        gui_status,
    ) = sys.argv[1:]
    print(json.dumps({
        "status": "ok",
        "user": user_name,
        "uid": int(uid_num),
        "gid": int(gid_num),
        "cwd": cwd_path,
        "projectedExtensions": int(ext_count),
        "rustAnalyzer": ra_ver,
        "rustc": rustc_ver,
        "go": go_ver,
        "tsc": tsc_ver,
        "guiStatus": dict(line.split("=", 1) for line in gui_status.splitlines() if "=" in line),
    }, indent=2))
    PY
    mv -f "$report.tmp" "$report"
  '';

  mountStoreClosurePy = pkgs.writeText "mount-store-closure-ro.py" ''
    """Read-only bind-mount a host /nix/store closure into a running container mount namespace."""

    import ctypes
    import os
    from pathlib import Path
    import subprocess
    import sys

    SYS_OPEN_TREE = 428
    SYS_MOVE_MOUNT = 429
    SYS_MOUNT_SETATTR = 442
    AT_FDCWD = -100
    AT_EMPTY_PATH = 0x1000
    AT_SYMLINK_NOFOLLOW = 0x100
    OPEN_TREE_CLONE = 1
    OPEN_TREE_CLOEXEC = 0o2000000
    MOVE_MOUNT_F_EMPTY_PATH = 0x00000004
    MOUNT_ATTR_RDONLY = 0x00000001
    CLONE_NEWNS = 0x00020000


    class MountAttr(ctypes.Structure):
        _fields_ = [
            ("attr_set", ctypes.c_uint64),
            ("attr_clr", ctypes.c_uint64),
            ("propagation", ctypes.c_uint64),
            ("userns_fd", ctypes.c_uint64),
        ]


    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.syscall.restype = ctypes.c_long


    def check_syscall(ret: int, desc: str) -> int:
        if ret < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"{desc}: {os.strerror(err)}")
        return ret


    def main() -> int:
        container_id = sys.argv[1]
        root_store_path = sys.argv[2]

        pid = int(
            subprocess.check_output(
                ["docker", "inspect", "-f", "{{.State.Pid}}", container_id],
                text=True,
            ).strip()
        )
        closure = subprocess.check_output(
            ["nix-store", "-qR", root_store_path],
            text=True,
        ).splitlines()

        existing = set(
            subprocess.check_output(
                [
                    "docker",
                    "exec",
                    container_id,
                    "python3",
                    "-c",
                    "import json, os, sys; paths = json.loads(sys.argv[1]); print('\\n'.join(p for p in paths if os.path.lexists(p)))",
                    json.dumps(closure) if "json" in globals() else __import__("json").dumps(closure),
                ],
                text=True,
            ).splitlines()
        )
        missing = [p for p in closure if p and p not in existing]
        if not missing:
            return 0

        # Prepare empty mountpoints inside container /nix/store owned by vscode.
        prep_payload = __import__("json").dumps(
            [{"path": p, "isDir": Path(p).is_dir()} for p in missing]
        )
        subprocess.run(
            [
                "docker",
                "exec",
                container_id,
                "python3",
                "-c",
                (
                    "import json, pathlib, sys; "
                    "items = json.loads(sys.argv[1]); "
                    "[pathlib.Path(i['path']).mkdir(parents=True, exist_ok=True) if i['isDir'] else pathlib.Path(i['path']).touch() for i in items]"
                ),
                prep_payload,
            ],
            check=True,
        )

        tree_fds: list[tuple[str, int]] = []
        for path in missing:
            raw = os.fsencode(path)
            tfd = check_syscall(
                libc.syscall(
                    ctypes.c_long(SYS_OPEN_TREE),
                    ctypes.c_int(AT_FDCWD),
                    ctypes.c_char_p(raw),
                    ctypes.c_uint(OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC | AT_SYMLINK_NOFOLLOW),
                ),
                f"open_tree({path})",
            )
            attr = MountAttr(attr_set=MOUNT_ATTR_RDONLY, attr_clr=0, propagation=0, userns_fd=0)
            check_syscall(
                libc.syscall(
                    ctypes.c_long(SYS_MOUNT_SETATTR),
                    ctypes.c_int(tfd),
                    ctypes.c_char_p(b""),
                    ctypes.c_uint(AT_EMPTY_PATH | AT_SYMLINK_NOFOLLOW),
                    ctypes.byref(attr),
                    ctypes.c_size_t(ctypes.sizeof(attr)),
                ),
                f"mount_setattr(RDONLY, {path})",
            )
            tree_fds.append((path, tfd))

        mnt_ns_fd = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY)
        child = os.fork()
        if child == 0:
            try:
                os.setns(mnt_ns_fd, CLONE_NEWNS)
                for path, tfd in tree_fds:
                    raw = os.fsencode(path)
                    check_syscall(
                        libc.syscall(
                            ctypes.c_long(SYS_MOVE_MOUNT),
                            ctypes.c_int(tfd),
                            ctypes.c_char_p(b""),
                            ctypes.c_int(AT_FDCWD),
                            ctypes.c_char_p(raw),
                            ctypes.c_uint(MOVE_MOUNT_F_EMPTY_PATH),
                        ),
                        f"move_mount({path})",
                    )
                os._exit(0)
            except Exception as exc:
                print(f"mount-store-closure-ro child error: {exc}", file=sys.stderr, flush=True)
                os._exit(1)

        _, status = os.waitpid(child, 0)
        os.close(mnt_ns_fd)
        for _, tfd in tree_fds:
            os.close(tfd)
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            raise SystemExit(f"Child mount process failed with status {status}")
        return 0


    if __name__ == "__main__":
        raise SystemExit(main())
  '';
  hostModules = import ./host-modules.nix;
in
core.lib.testing.mkTest pkgs (
  { ... }:
  {
    name = "devcontainers-editor-wayland-workflow";
    globalTimeout = 2400;
    qemu.forceAccel = true;
    node.pkgsReadOnly = false;

    nodes.machine =
      { pkgs, ... }:
      {
        imports = [
          (hostModules.mkContainerHostModule {
            user = "desktop";
            uid = 1000;
            gid = 1000;
          })
          (hostModules.mkSwayEditorModule {
            user = "desktop";
            uid = 1000;
            gid = 1000;
          })
        ];

        users.users.desktop.group = "desktop";

        virtualisation = {
          cores = 4;
          memorySize = 8192;
          diskSize = 16384;
          emptyDiskImages = [
            {
              size = 65536;
              driveConfig.driveExtraOpts.cache = "unsafe";
            }
          ];
          fileSystems."/var/lib/docker" = {
            device = "/dev/vdb";
            fsType = "ext4";
            autoFormat = true;
            options = [ "noatime" ];
          };
        };

        networking.firewall.enable = false;

        environment.systemPackages = [
          pkgs.curl
          pkgs.findutils
          pkgs.foot
          pkgs.gnutar
          pkgs.gzip
          pkgs.iproute2
          pkgs.jq
          pkgs.netpbm
          pkgs.python3
          pkgs.skopeo
          pkgs.util-linux
          pkgs.wayland-utils
        ];
      };

    testScript = ''
      import json
      from pathlib import Path
      import runpy
      import shlex
      import struct
      import time

      gui = runpy.run_path("${core.lib.testing.guiPy}")
      runtime = runpy.run_path("${core.lib.testing.runtimePy}")
      Desktop = gui["Desktop"]
      desktop = Desktop(machine, user="desktop", uid=1000)

      OCI_DIR = ${builtins.toJSON "${images.oci}"}
      LOAD_IMAGE_SH = ${builtins.toJSON "${../../scripts/load-image.sh}"}
      FOOT_PKG = ${builtins.toJSON "${pkgs.foot}"}
      PLAYWRIGHT_PYTHON = ${builtins.toJSON "${playwrightPython}/bin/python3"}
      TESTING_DIR = ${builtins.toJSON "${core.lib.testing.testingDir}"}
      EDITOR_SESSION_PY = ${builtins.toJSON "${./editor_session.py}"}
      TERMINAL_VERIFY_SH = ${builtins.toJSON "${terminalVerifySh}"}
      MOUNT_CLOSURE_PY = ${builtins.toJSON "${mountStoreClosurePy}"}
      LATEST_REF = "ghcr.io/hellodword/devcontainers-dev:latest"

      def q(val: str) -> str:
          return shlex.quote(str(val))

      def as_desktop(cmd: str) -> str:
          return "su - desktop -c " + q(cmd)

      session_log = "/home/desktop/editor-state/session.log"
      terminal_files = (
          "/home/desktop/workspace/.terminal-error.log /home/desktop/workspace/.terminal-started "
          "/home/desktop/workspace/.terminal-report.json"
      )
      foot_log = "/home/desktop/workspace/.foot.log"
      foot_tail = f"tail -n 10 {foot_log} 2>/dev/null | tail -c 2048 || true"
      captures = [
          (machine, "docker", "journalctl -u docker --no-pager -n 200"),
          (machine, "greetd", "journalctl -u greetd --no-pager -n 120"),
          (machine, "user-journal", "journalctl _UID=1000 --no-pager -n 200"),
          (machine, "session-log", f"tail -n +1 {session_log} {terminal_files} 2>/dev/null || true"),
          (machine, "foot-log", foot_tail),
          (machine, "vscode-log", "cat /home/desktop/editor-state/artifacts/vscode.log || true"),
          (machine, "vscode-aria", "cat /home/desktop/editor-state/artifacts/vscode-accessibility.txt || true"),
          (
              machine,
              "remotecontainers-log",
              "grep -R -H -n . /home/desktop/.config/Code/logs/*/window*/exthost/ms-vscode-remote.remote-containers/ 2>/dev/null | tail -n 250 || true",
          ),
      ]

      with runtime["scenario"]([machine], captures, [desktop]):
          start_all()
          machine.succeed("findmnt -n /var/lib/docker | grep -F /dev/vdb")
          machine.wait_for_unit("docker.service")
          machine.wait_until_succeeds(as_desktop("docker info >/dev/null"), timeout=60)
          machine.succeed(
              "install -d -m 1777 /var/lib/docker/.load-tmp /var/tmp/devcontainer-load && "
              "mount --bind /var/lib/docker/.load-tmp /var/tmp/devcontainer-load"
          )
          gui["wait_for_session"](
              machine,
              "sway",
              desktop.session_command,
              target_unit="sway-ready.target",
              require_fcitx=False,
          )
          desktop.inhibit_idle()

          with subtest("1. Load :latest directly from store OCI layout and sever all outbound network"):
              machine.succeed(
                  as_desktop(
                      f"TMPDIR=/var/tmp/devcontainer-load OCI_DIR={q(OCI_DIR)} bash {q(LOAD_IMAGE_SH)} latest"
                  ),
                  timeout=900,
              )

              machine.succeed(
                  "systemctl stop dhcpcd.service || true && "
                  "ip route del default || true && "
                  "ip -6 route del default || true && "
                  "ip addr flush dev eth0 || true && "
                  "ip link set eth0 down"
              )
              # Verify host outbound IP/DNS are completely unreachable while loopback works.
              machine.succeed(
                  "! curl -sS --connect-timeout 2 http://1.1.1.1 >/dev/null 2>&1 && "
                  "! curl -sS --connect-timeout 2 https://cache.nixos.org >/dev/null 2>&1 && "
                  "ip addr show dev lo | grep -Fq '127.0.0.1'"
              )

          with subtest("2. Prepare minimal workspace with image-only devcontainer.json"):
              prep_workspace = """
      set -euo pipefail
      rm -rf /home/desktop/workspace /home/desktop/editor-state
      mkdir -p /home/desktop/workspace/.devcontainer /home/desktop/editor-state /home/desktop/.config/Code/User
      cat <<'EOF' > /home/desktop/.config/Code/User/settings.json
      {
        "remote.serverDownloadBaseUrl": "http://127.0.0.1:9/offline-cache-only",
        "remote.serverDownloadFolder": "/home/desktop/.cache/vscode-server-downloads",
        "dev.containers.cacheVolume": false,
        "dev.containers.mountWaylandSocket": true,
        "dev.containers.copyGitConfig": false,
        "dev.containers.defaultExtensions": [],
        "dev.containers.dockerCredentialHelper": false,
        "dev.containers.dockerPath": "docker",
        "dev.containers.dockerSocketPath": "/var/run/docker.sock",
        "dev.containers.gpuAvailability": "none",
        "dev.containers.logLevel": "trace",
        "remote.autoForwardPorts": false,
        "security.workspace.trust.emptyWindow": false,
        "security.workspace.trust.enabled": false,
        "security.workspace.trust.startupPrompt": "never",
        "workbench.startupEditor": "none",
        "workbench.welcomePage.walkthroughs.openOnInstall": false,
        "extensions.autoCheckUpdates": false,
        "extensions.autoUpdate": false,
        "extensions.ignoreRecommendations": true,
        "update.mode": "none",
        "telemetry.enableTelemetry": false,
        "telemetry.telemetryLevel": "off",
        "chat.disableAIFeatures": true,
        "chat.commandCenter.enabled": false,
        "chat.agent.enabled": false,
        "chat.detectParticipant.enabled": false,
        "chat.titleBar.signIn.enabled": false,
        "window.restoreWindows": "none",
        "window.titleBarStyle": "custom"
      }
      EOF
      chmod 0644 /home/desktop/.config/Code/User/settings.json
      compgen -G '/home/desktop/.cache/vscode-server-downloads/*/vscode-server-linux-*.tar.gz' >/dev/null
      cat <<'EOF' > /home/desktop/workspace/.devcontainer/devcontainer.json
      {
        "image": "ghcr.io/hellodword/devcontainers-dev:latest"
      }
      EOF
      cat <<'EOF' > /home/desktop/workspace/main.rs
      fn main() {
          println!("offline-rust");
      }
      EOF
      cat <<'EOF' > /home/desktop/workspace/app.py
      def add(left: int, right: int) -> int:
          return left + right


      if __name__ == "__main__":
          print(add(20, 22))
      EOF
      cat <<'EOF' > /home/desktop/workspace/sample.nix
      x: x + 1
      EOF
      cat <<'EOF' > /home/desktop/workspace/main.go
      package main

      import "fmt"

      func main() {
      	fmt.Println("offline-go")
      }
      EOF
      cat <<'EOF' > /home/desktop/workspace/index.ts
      export const answer: number = 42;
      EOF
      chown -R desktop:desktop /home/desktop/workspace /home/desktop/editor-state /home/desktop/.config /home/desktop/.cache
      """
              machine.succeed(prep_workspace)
              cfg_json = json.loads(
                  machine.succeed("cat /home/desktop/workspace/.devcontainer/devcontainer.json")
              )
              assert cfg_json == {"image": LATEST_REF}, f"Unexpected devcontainer.json: {cfg_json!r}"

          with subtest("3. Attach offline VS Code Stable in Sway, verify projected extensions, RO mounts, and tools"):
              launch_cmd = (
                  f"PYTHONPATH={q(TESTING_DIR)} "
                  f"{q(PLAYWRIGHT_PYTHON)} {q(EDITOR_SESSION_PY)} "
                  f"/home/desktop/workspace /home/desktop/editor-state {q(TERMINAL_VERIFY_SH)} "
                  ">/home/desktop/editor-state/session.log 2>&1"
              )
              machine.succeed(
                  "runuser -u desktop -- env XDG_RUNTIME_DIR=/run/user/1000 "
                  "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus "
                  f"systemd-run --user --unit=vscode-editor-e2e sh -c {q(launch_cmd)}"
              )

              deadline = time.monotonic() + 360
              observed_start = False
              rc_state, state_u = -1, ""
              state_summary = ""
              while True:
                  remaining = deadline - time.monotonic()
                  if remaining > 0:
                      rc_state, state_u = machine.execute(
                          "runuser -u desktop -- env XDG_RUNTIME_DIR=/run/user/1000 "
                          "systemctl --user show -p ActiveState -p Result -p ExecMainPID -p ExecMainStatus "
                          "vscode-editor-e2e.service 2>&1",
                          timeout=remaining,
                      )
                  state = dict(line.split("=", 1) for line in state_u.splitlines() if "=" in line) if rc_state == 0 else {}
                  active = state.get("ActiveState")
                  if active:
                      state_summary = " ".join(state_u.split())[:384]
                  if active in ("active", "deactivating") or state.get("ExecMainPID") not in (None, "", "0"):
                      observed_start = True
                  failed = active == "failed" or state.get("Result") not in (None, "", "success")
                  remaining = deadline - time.monotonic()
                  ready = False
                  if not failed and remaining > 0:
                      ready = machine.execute("test -f /home/desktop/editor-state/session-ready.json", timeout=remaining)[0] == 0
                      remaining = deadline - time.monotonic()
                  if failed:
                      reason = "failed early"
                  elif ready and remaining >= 0:
                      break
                  elif active == "inactive" and observed_start and remaining >= 0:
                      reason = "exited without session-ready.json"
                  elif remaining > 0:
                      time.sleep(min(1.0, remaining))
                      continue
                  elif not active:
                      reason = f"systemd query failed (exit {rc_state}): {state_u.strip()[-384:]}"
                  elif not observed_start:
                      reason = "startup not observed within 360s"
                  else:
                      reason = "timed out waiting for session-ready.json after 360s"
                  logs = session_log if failed else f"{session_log} {terminal_files}"
                  log_text = machine.succeed(
                      f"grep '^VS Code phase: ' {session_log} 2>/dev/null | tail -n 1 || true; "
                      f"cat {logs} 2>/dev/null | tail -n 14 | tail -c 4096 || true"
                  )
                  raise AssertionError(f"vscode-editor-e2e {reason} ({state_summary})\n{log_text}")

              report = json.loads(machine.succeed("cat /home/desktop/editor-state/session-ready.json"))
              assert report["status"] == "ok", report
              assert report["user"] == "vscode" and report["uid"] == 1000, report
              assert report["cwd"] == "/workspaces/workspace", report
              assert report["guiStatus"].get("backend") == "wayland", report
              assert report["guiStatus"].get("wayland_socket_valid") == "1", report
              cid = report["containerId"]

              # Save terminal verification report to $out/
              (Path(machine.out_dir) / "editor-terminal-report.json").write_text(
                  json.dumps(report, indent=2) + "\n", encoding="utf-8"
              )

          with subtest("4. Bind-mount pkgs.foot closure read-only into container, verify Sway Wayland window, and capture 1920x1080 screenshot"):
              machine.succeed(f"python3 {q(MOUNT_CLOSURE_PY)} {q(cid)} {q(FOOT_PKG)}", timeout=120)

              # Confirm pkgs.foot inside container is genuinely mounted read-only.
              machine.succeed(
                  as_desktop(
                      f"docker exec {q(cid)} bash -euo pipefail -c "
                      + q(
                          f"test -x {q(FOOT_PKG)}/bin/foot && "
                          f"if touch {q(FOOT_PKG)}/ro-probe 2>/dev/null; then exit 1; fi"
                      )
                  )
              )

              # Launch native Wayland foot client inside the running Dev Container.
              foot_inner = (
                  "exec >/workspaces/workspace/.foot.log 2>&1; "
                  "trap 'printf \"\\nfoot exit=%d\\n\" \"$?\"' EXIT; "
                  "echo 'starting foot'; "
                  ". /run/user/1000/devcontainer-gui-env.sh && "
                  f"{q(FOOT_PKG)}/bin/foot sh -c "
                  + q(
                      "printf '=== Native Wayland foot inside :latest Dev Container ===\\n'; "
                      "id; pwd; devcontainer-gui-env status; echo; wayland-info | head -n 16; sleep 300"
                  )
              )
              launch_rc, launch_output = machine.execute(
                  as_desktop(f"docker exec -d {q(cid)} bash -lc {q(foot_inner)}") + " 2>&1"
              )
              if launch_rc != 0:
                  raise AssertionError(f"docker exec -d failed to launch foot (exit {launch_rc}): {launch_output[-512:]!r}")

              wait_for_foot = runpy.run_path(EDITOR_SESSION_PY)["wait_for_foot"]
              sway_tree = wait_for_foot(
                  lambda: machine.execute(desktop.session_command("swaymsg -t get_tree")),
                  lambda: machine.succeed(foot_tail),
                  timeout=60,
              )
              (Path(machine.out_dir) / "sway-tree.json").write_text(sway_tree, encoding="utf-8")

              screenshot_path = Path(machine.out_dir) / "sway-vscode-wayland-foot.png"
              desktop.screenshot(str(screenshot_path))
              assert screenshot_path.is_file(), "Expected QMP screenshot file to exist"
              png_header = screenshot_path.read_bytes()[:24]
              assert png_header[:8] == b"\x89PNG\r\n\x1a\n", "Invalid PNG signature"
              width, height = struct.unpack(">II", png_header[16:24])
              assert (width, height) == (1920, 1080), f"Expected 1920x1080 screenshot, got {width}x{height}"

              # Signal VS Code session helper to close cleanly and wait for unit completion.
              machine.succeed("touch /home/desktop/editor-state/close-vscode && chown desktop:desktop /home/desktop/editor-state/close-vscode")
              machine.wait_until_succeeds(
                  "runuser -u desktop -- env XDG_RUNTIME_DIR=/run/user/1000 "
                  "systemctl --user show -p ActiveState vscode-editor-e2e.service | grep -Fq 'ActiveState=inactive'",
                  timeout=60,
              )
              machine.succeed(as_desktop(f"docker rm -f {q(cid)} >/dev/null 2>&1 || true"))

          with subtest("5. Verify root-level .devcontainer.json read-only mount protection"):
              root_cfg_ws = "/home/desktop/root-cfg-workspace"
              machine.succeed(
                  f"rm -rf {q(root_cfg_ws)} && "
                  f"mkdir -p {q(root_cfg_ws)} && "
                  f"printf '%s\\n' {q(json.dumps({'image': LATEST_REF}))} > {q(root_cfg_ws)}/.devcontainer.json && "
                  f"chown -R desktop:desktop {q(root_cfg_ws)}"
              )
              try:
                  ro_probe_script = (
                      "set -euo pipefail; "
                      'jq -e --arg img "$EXPECTED_IMAGE" \'.image == $img\' /workspaces/root-cfg-workspace/.devcontainer.json >/dev/null; '
                      'if (printf "{}" > /workspaces/root-cfg-workspace/.devcontainer.json) 2>/dev/null; then '
                      '  echo ".devcontainer.json expected=read-only actual=writable" >&2; exit 1; '
                      "fi; "
                      "if rm -f /workspaces/root-cfg-workspace/.devcontainer.json 2>/dev/null; then "
                      '  echo ".devcontainer.json expected=protected actual=removable" >&2; exit 1; '
                      "fi; "
                      "echo ok > /workspaces/root-cfg-workspace/writable-probe.txt"
                  )
                  machine.succeed(
                      as_desktop(
                          f"docker run --rm --network none "
                          f"-e EXPECTED_IMAGE={q(LATEST_REF)} "
                          f"-v {q(root_cfg_ws)}:/workspaces/root-cfg-workspace "
                          f"-v {q(root_cfg_ws)}/.devcontainer.json:/workspaces/root-cfg-workspace/.devcontainer.json:ro "
                          f"-w /workspaces/root-cfg-workspace "
                          f"{LATEST_REF} bash -c "
                          + q(ro_probe_script)
                      ),
                      timeout=60,
                  )
                  host_cfg = json.loads(
                      machine.succeed(f"cat {q(root_cfg_ws)}/.devcontainer.json")
                  )
                  assert host_cfg == {"image": LATEST_REF}, (
                      f"Host .devcontainer.json modified: {host_cfg!r}"
                  )
                  assert (
                      machine.succeed(f"cat {q(root_cfg_ws)}/writable-probe.txt").strip()
                      == "ok"
                  )
                  machine.succeed(f"test ! -e {q(root_cfg_ws)}/.devcontainer")
              finally:
                  machine.succeed(f"rm -rf {q(root_cfg_ws)}")
    '';
  }
)
