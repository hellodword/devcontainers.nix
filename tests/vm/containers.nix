# Workflow 1: Container runtime contract, concurrent lifecycle & nested cache mounts, 100ms cache probes,
# thin UID/GID derivation, offline devpkg, single-user Nix build + GC survival, and gVisor.
{
  pkgs,
  core,
  inputs,
  images,
}:
let
  goPkg = pkgs.go_latest or pkgs.go;
  nodePkg = pkgs.nodejs;
  expectedRevision = images.revision;
  expectedStorePaths = builtins.toJSON {
    nixpkgs = "${inputs.nixpkgs.outPath}";
    rustOverlay = "${inputs.rust-overlay.outPath}";
    rustToolchain = "${images.rustToolchain}";
    bash = "${pkgs.bash}/bin/bash";
    gcc = "${pkgs.gcc}";
    go = "${goPkg}";
    nodejs = "${nodePkg}";
    python3 = "${pkgs.python3}";
    stdenv = "${pkgs.stdenv}";
  };

  concurrentLifecyclePy = pkgs.writeText "check-concurrent-lifecycle.py" ''
    import os
    import pathlib
    import subprocess
    import tempfile

    EXTENSION_TARGETS = ${builtins.toJSON images.editor.projectionTargets}
    EXTENSION_PATHS = ${builtins.toJSON images.editor.extensionStorePaths}

    def check_extension_projection(home):
        expected = {path.name: path.resolve(strict=True) for path in map(pathlib.Path, EXTENSION_PATHS)}
        for target in map(pathlib.Path, EXTENSION_TARGETS):
            directory = home / target.relative_to("/home/vscode")
            entries = {entry.name: entry for entry in directory.iterdir()}
            assert entries.keys() == expected.keys(), (directory, entries.keys(), expected.keys())
            for name, entry in entries.items():
                assert entry.is_symlink() and entry.resolve(strict=True) == expected[name], entry

    for trial in range(5):
        with tempfile.TemporaryDirectory(prefix=f"home-race-{trial}-") as temp_home:
            env = dict(os.environ, HOME=temp_home)
            for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
                env.pop(key, None)
            procs = [
                subprocess.Popen(["devcontainer-task-runner", "run", "postCreate"], env=env)
                for _ in range(4)
            ]
            codes = [proc.wait(timeout=30) for proc in procs]
            assert all(code == 0 for code in codes), (trial, codes)
            check_extension_projection(pathlib.Path(temp_home))

    procs = [
        *[subprocess.Popen(["devcontainer-task-runner", "run", "postCreate"]) for _ in range(4)],
        *[subprocess.Popen(["devcontainer-task-runner", "run", "postStart"]) for _ in range(2)],
    ]
    codes = [proc.wait(timeout=30) for proc in procs]
    assert all(code == 0 for code in codes), codes
    status_out = subprocess.check_output(["devcontainer-task-runner", "status"], text=True)
    assert sorted(status_out.splitlines()) == ["postCreate\tdone", "postStart\tdone"], status_out
    check_extension_projection(pathlib.Path.home())
  '';
  hostModules = import ./host-modules.nix;
  ncpsPubKey = "devcontainer-local-1:R5qKwREJQgkNP38RhFlfDYev7KYt/Aak+pGyyGolQwQ=";
in
core.lib.testing.mkTest pkgs (_: {
  name = "devcontainers-containers-workflow";
  globalTimeout = 2400;
  qemu.forceAccel = true;

  nodes.machine =
    { pkgs, ... }:
    {
      imports = [
        (hostModules.mkContainerHostModule {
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
        qemu.options = [ "-cpu host" ];
      };

      services.ncps = {
        enable = true;
        server.addr = "172.17.0.1:37517";
        analytics.reporting.enable = false;
        cache = {
          hostName = "machine";
          maxSize = "2G";
          lru.schedule = "15 * * * *";
          signNarinfo = false;
          allowPutVerb = true;
          requireTrustedSignature = true;
          trustedUploadKeys = [ ncpsPubKey ];
          # ncps 0.10.1 requires at least one upstream URL at startup; closed loopback port 9 fails fast offline.
          upstream.urls = [ "http://127.0.0.1:9" ];
          upstream.publicKeys = [ ];
        };
      };

      systemd.services.ncps = {
        after = [ "docker.service" ];
        requires = [ "docker.service" ];
        wantedBy = [
          "docker.service"
          "multi-user.target"
        ];
      };

      networking.firewall = {
        enable = true;
        interfaces."docker0".allowedTCPPorts = [
          37516
          37517
        ];
        interfaces."br-+".allowedTCPPorts = [
          37516
          37517
        ];
      };

      environment.systemPackages = [
        pkgs.python3
      ];
    };

  testScript = ''
    import base64
    import hashlib
    import json
    import runpy
    import shlex
    import uuid

    runtime = runpy.run_path("${core.lib.testing.runtimePy}")

    OCI_DIR = ${builtins.toJSON "${images.oci}"}
    LOAD_IMAGE_SH = ${builtins.toJSON "${../../scripts/load-image.sh}"}
    CONCURRENT_LIFECYCLE_PY = ${builtins.toJSON "${concurrentLifecyclePy}"}
    EXPECTED_REVISION = ${builtins.toJSON expectedRevision}
    EXPECTED_PATHS = json.loads(${builtins.toJSON expectedStorePaths})
    NCPS_PUBKEY = ${builtins.toJSON ncpsPubKey}
    IMAGE_REF = "ghcr.io/hellodword/devcontainers-dev:latest"

    def _derive_ncps_secret_key() -> str:
        p = 2**255 - 19
        d = (-121665 * pow(121666, -1, p)) % p
        bx = 15112221349535400772501151409588531511454012693041857206046113283949847762202
        by = 46316835694926478169428394003475163141307993866256225615783033603165251855960

        def add(p1, p2):
            x1, y1, z1, t1 = p1
            x2, y2, z2, t2 = p2
            a = ((y1 - x1) * (y2 - x2)) % p
            b = ((y1 + x1) * (y2 + x2)) % p
            c = (2 * d * t1 * t2) % p
            dd = (2 * z1 * z2) % p
            e, f, g, h = (b - a) % p, (dd - c) % p, (dd + c) % p, (b + a) % p
            return ((e * f) % p, (g * h) % p, (f * g) % p, (e * h) % p)

        seed = hashlib.sha256(b"devcontainer-ncps-vm-fixture-v1").digest()
        scalar = int.from_bytes(hashlib.sha512(seed).digest()[:32], "little")
        scalar = (scalar & ((1 << 254) - 8)) | (1 << 254)
        res = (0, 1, 1, 0)
        cur = (bx, by, 1, (bx * by) % p)
        while scalar > 0:
            if scalar & 1:
                res = add(res, cur)
            cur = add(cur, cur)
            scalar >>= 1
        inv_z = pow(res[2], -1, p)
        px = (res[0] * inv_z) % p
        py = (res[1] * inv_z) % p
        pub = bytearray(py.to_bytes(32, "little"))
        if px & 1:
            pub[31] |= 0x80
        key_name, expected_pub_b64 = NCPS_PUBKEY.split(":", 1)
        assert base64.b64encode(bytes(pub)).decode("ascii") == expected_pub_b64
        return f"{key_name}:{base64.b64encode(seed + bytes(pub)).decode('ascii')}"

    def q(val: str) -> str:
        return shlex.quote(str(val))

    def as_desktop(cmd: str) -> str:
        return "su - desktop -c " + q(cmd)

    captures = [
        (machine, "docker", "journalctl -u docker --no-pager -n 200"),
        (machine, "ncps", "journalctl -u ncps --no-pager -n 200"),
        (machine, "containers", "su - desktop -c 'docker ps -a'"),
    ]

    with runtime["scenario"]([machine], captures):
      start_all()
      machine.succeed("findmnt -n /var/lib/docker | grep -F /dev/vdb")
      machine.wait_for_unit("docker.service")
      machine.wait_for_unit("ncps.service")
      machine.wait_until_succeeds("curl -fsS http://172.17.0.1:37517/nix-cache-info >/dev/null", timeout=30)
      machine.wait_until_succeeds(as_desktop("docker info >/dev/null"), timeout=60)
      machine.succeed(
          "install -d -m 1777 /var/lib/docker/.load-tmp /var/tmp/devcontainer-load && "
          "mount --bind /var/lib/docker/.load-tmp /var/tmp/devcontainer-load"
      )

      with subtest("1. Import image via load-image.sh and verify runc runtime contract"):
          machine.succeed(
              as_desktop(
                  f"TMPDIR=/var/tmp/devcontainer-load OCI_DIR={q(OCI_DIR)} bash {q(LOAD_IMAGE_SH)} latest"
              ),
              timeout=900,
          )

          # Default vscode (1000:1000) identity, /workspaces, XDG, and machine-id.
          machine.succeed(
              as_desktop(
                  f"docker run --rm {IMAGE_REF} bash -euo pipefail -c "
                  + q(
                      'test "$(id -un)" = vscode && '
                      'test "$(id -u)" = 1000 && '
                      'test "$(id -gn)" = vscode && '
                      'test "$(id -g)" = 1000 && '
                      'test "$PWD" = /workspaces && '
                      'test "$(stat -c %a /workspaces)" = 1777 && '
                      'test "$HOME" = /home/vscode && '
                      'test "$XDG_RUNTIME_DIR" = /run/user/1000 && '
                      'test "$(stat -c %a "$XDG_RUNTIME_DIR")" = 700 && '
                      'test -s /etc/machine-id && '
                      'cmp -s /etc/machine-id /var/lib/dbus/machine-id && '
                      'test "$(cat /etc/timezone)" = UTC && '
                      'test "$(date -d @0 +%z)" = +0000'
                  )
              ),
              timeout=60,
          )

          machine.succeed(
              as_desktop(
                  f"docker run --rm -e TZ=Asia/Tokyo {IMAGE_REF} bash -euo pipefail -c "
                  + q(
                      'test "$(cat /etc/timezone)" = Asia/Tokyo && '
                      'test "$(env -u TZ date -d @0 +%z)" = +0900 && '
                      'test "$(node -p "Intl.DateTimeFormat().resolvedOptions().timeZone")" = Asia/Tokyo'
                  )
              ),
              timeout=60,
          )

          # Reject --user 0 with exact exit code 126.
          rc, out = machine.execute(as_desktop(f"docker run --rm --user 0 {IMAGE_REF} id 2>&1"), timeout=30)
          assert rc == 126, f"Expected exit 126 for --user 0, got rc={rc}: {out!r}"

          # One-shot command argument passthrough (spaces & special characters) + exit code preservation.
          passthrough = machine.succeed(
              as_desktop(
                  f"docker run --rm {IMAGE_REF} bash -c 'printf \"%s|%s\\n\" \"$1\" \"$2\"' _ "
                  + q("hello world")
                  + " "
                  + q('$HOME "quoted" !')
              ),
              timeout=30,
          ).strip()
          assert passthrough == 'hello world|$HOME "quoted" !', f"Unexpected passthrough: {passthrough!r}"

          rc_custom, _ = machine.execute(as_desktop(f"docker run --rm {IMAGE_REF} bash -c 'exit 42'"), timeout=30)
          assert rc_custom == 42, f"Expected exit code 42 passthrough, got {rc_custom}"

          # Exercise ll and Readline completion through the default interactive shell.
          pty_script = f"""
    import os, pty, select, subprocess, time
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["docker", "run", "--rm", "-it", {IMAGE_REF!r}],
        stdin=slave, stdout=slave, stderr=slave, close_fds=True,
    )
    os.close(slave)
    buf = bytearray()
    prompt_deadline = time.monotonic() + 20
    while time.monotonic() < prompt_deadline:
        r, _, _ = select.select([master], [], [], 0.25)
        if r:
            chunk = os.read(master, 4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"$" in buf or b"#" in buf:
                break
        elif proc.poll() is not None:
            break
    # Only a successful pipeline can produce this exit code, even if the PTY echoes input.
    cmd = (
        b"set -o pipefail\\n"
        b"ll -d . >/dev/null || exit 1\\n"
        b"devpkg list --j\\t | jq -e '.elements | objects' >/dev/null && exit 42\\n"
        b"exit 1\\n"
    )
    os.write(master, cmd)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        r, _, _ = select.select([master], [], [], 0.5)
        if r:
            try:
                chunk = os.read(master, 4096)
                if not chunk:
                    break
                buf.extend(chunk)
            except OSError:
                break
        elif proc.poll() is not None:
            break
    os.close(master)
    rc = proc.wait(timeout=10)
    text = buf.decode("utf-8", "replace")
    assert rc == 42, (rc, text)
    """
          machine.succeed(as_desktop("python3 -c " + q(pty_script)), timeout=60)

          # Detached sleep infinity + docker stop -t 5 handled by tini in < 2s.
          cname = "stop-check"
          machine.succeed(as_desktop(f"docker rm -f {cname} >/dev/null 2>&1 || true"))
          machine.succeed(as_desktop(f"docker run -d --name {cname} {IMAGE_REF} sleep infinity"), timeout=30)
          machine.wait_until_succeeds(
              as_desktop(
                  f"docker exec {cname} bash -euo pipefail -c "
                  + q(
                      'test "$LANG" = en_US.UTF-8 && '
                      'test -r "$LOCALE_ARCHIVE" && '
                      'test -r "$SSL_CERT_FILE" && '
                      'grep -q "BEGIN CERTIFICATE" "$SSL_CERT_FILE" && '
                      'fc-match "sans-serif:lang=zh-cn:charset=0x95e8" | grep -Fq "Noto Sans CJK SC" && '
                      'fc-match "emoji:charset=0x1f600" | grep -Fq "Noto Color Emoji"'
                  )
              ),
              timeout=30,
          )
          toolchain_loop = """
          set -euo pipefail
          test "$(id -un):$(id -u):$(id -g)" = "vscode:1000:1000"
          for bin in nix python3 rustc; do
            resolved="$(command -v "$bin")"
            test "$resolved" = "/usr/bin/$bin"
            "$bin" --version </dev/null
          done
          """
          machine.succeed(
              as_desktop(f"docker exec {cname} bash -c " + q(toolchain_loop)),
              timeout=90,
          )
          stop_elapsed_str = machine.succeed(
              as_desktop(
                  "python3 -c "
                  + q(
                      f"import subprocess, time; t0 = time.monotonic(); "
                      f"subprocess.run(['docker', 'stop', '-t', '5', {cname!r}], stdout=subprocess.DEVNULL, check=True); "
                      f"print(f'{{time.monotonic() - t0:.4f}}')"
                  )
              ),
              timeout=15,
          ).strip()
          elapsed = float(stop_elapsed_str.splitlines()[-1])
          exit_code = int(
              machine.succeed(
                  as_desktop(f"docker inspect -f '{{{{.State.ExitCode}}}}' {cname}")
              ).strip()
          )
          machine.succeed(as_desktop(f"docker rm -f {cname}"))
          assert elapsed < 2.0, f"docker stop took {elapsed:.2f}s (expected < 2.0s via tini)"
          assert exit_code in (0, 143), f"Unexpected exit code after SIGTERM: {exit_code}"

      with subtest("2. Verify container revision label, concurrent lifecycle projection, and nested cache mount ownership"):
          machine.succeed(as_desktop(f"docker run -d --name check-latest {IMAGE_REF} sleep infinity"), timeout=30)
          try:
              base_container_rev = machine.succeed(
                  as_desktop(
                      "docker inspect check-latest --format '{{ index .Config.Labels \"org.opencontainers.image.revision\" }}'"
                  )
              ).strip()
              assert base_container_rev == EXPECTED_REVISION, (
                  f"Expected base container revision {EXPECTED_REVISION!r}, got {base_container_rev!r}"
              )

              machine.succeed(
                  as_desktop(
                      f"docker cp {q(CONCURRENT_LIFECYCLE_PY)} check-latest:/tmp/check-concurrent-lifecycle.py && "
                      "docker exec check-latest python3 /tmp/check-concurrent-lifecycle.py"
                  ),
                  timeout=90,
              )
              machine.succeed(
                  "rm -rf /tmp/pnpm-ws /tmp/pnpm-store && mkdir -p /tmp/pnpm-ws /tmp/pnpm-store && chown 1000:1000 /tmp/pnpm-ws /tmp/pnpm-store"
              )
              pnpm_store = machine.succeed(
                  as_desktop(
                      f"docker run --rm "
                      f"-v /tmp/pnpm-ws:/workspaces/pnpm-ws "
                      f"-v /tmp/pnpm-store:/home/vscode/.cache/pnpm/store "
                      f"-w /workspaces/pnpm-ws {IMAGE_REF} bash -euo pipefail -c "
                      + q("touch /home/vscode/.cache/pnpm/metadata-probe && pnpm store path")
                  ),
                  timeout=60,
              ).strip()
              machine.succeed("rm -rf /tmp/pnpm-ws /tmp/pnpm-store")
              assert pnpm_store.startswith("/home/vscode/.cache/pnpm/store"), (
                  f"Expected pnpm store under /home/vscode/.cache/pnpm/store, got {pnpm_store!r}"
              )
          finally:
              machine.succeed(as_desktop("docker rm -f check-latest"))

      with subtest("3. Verify explicit opt-in host cache endpoints on 172.17.0.1:37516 and 172.17.0.1:37517"):
          machine.succeed(
              "rm -rf /tmp/mock-harmonia && mkdir -p /tmp/mock-harmonia && "
              "systemd-run --unit=mock-harmonia-37516 "
              "python3 -m http.server 37516 --bind 172.17.0.1 --directory /tmp/mock-harmonia"
          )
          try:
              machine.wait_until_succeeds("curl -fsS http://172.17.0.1:37516/ >/dev/null", timeout=15)
              machine.wait_until_succeeds("curl -fsS http://172.17.0.1:37517/nix-cache-info >/dev/null", timeout=15)

              default_rc, default_out = machine.execute(
                  as_desktop(
                      "err_file=$(mktemp) || exit $?; "
                      "trap 'rm -f \"$err_file\"' EXIT; "
                      f"docker run --rm {IMAGE_REF} bash -euo pipefail -c "
                      + q(
                          "conf=/home/vscode/.local/state/devcontainer/nix-local-cache.conf; "
                          'test ! -e "$conf" || { echo "Unexpected default cache file: $conf" >&2; exit 1; }; '
                          "nix config show substituters"
                      )
                      + ' 2>"$err_file" || { rc=$?; cat "$err_file"; exit "$rc"; }; '
                      'err=$(cat "$err_file") || exit $?; '
                      'test -z "$err" || { echo "Unexpected stderr from successful docker run: $err"; exit 1; }'
                  ) + " 2>&1",
                  timeout=60,
              )
              assert default_rc == 0, f"Default cache check failed (exit {default_rc}): {default_out!r}"
              assert "172.17.0.1:37516" not in default_out, f"Unexpected host store cache without explicit env: {default_out!r}"
              assert "172.17.0.1:37517" not in default_out, f"Unexpected shared ncps cache without explicit env: {default_out!r}"

              rc_missing_key, out_missing_key = machine.execute(
                  as_desktop(
                      f"docker run --rm -e DEVCONTAINER_SHARED_CACHE_ADDR=172.17.0.1:37517 {IMAGE_REF} true 2>&1"
                  ),
                  timeout=30,
              )
              assert rc_missing_key == 2, (
                  f"Expected exit 2 when DEVCONTAINER_SHARED_CACHE_PUBKEY is missing, got {rc_missing_key}: {out_missing_key!r}"
              )

              explicit_env = (
                  "-e DEVCONTAINER_HOST_STORE_CACHE_ADDR=172.17.0.1:37516 "
                  "-e DEVCONTAINER_SHARED_CACHE_ADDR=172.17.0.1:37517 "
                  f"-e DEVCONTAINER_SHARED_CACHE_PUBKEY={q(NCPS_PUBKEY)}"
              )
              probe_partial = machine.succeed(
                  as_desktop(
                      f"docker run --rm {explicit_env} {IMAGE_REF} bash -euo pipefail -c "
                      + q(
                          "conf=/home/vscode/.local/state/devcontainer/nix-local-cache.conf && "
                          'test -f "$conf" && '
                          '! grep -Fq "trusted=1" "$conf" && '
                          '! grep -Fq "post-build-hook" "$conf" && '
                          "nix config show substituters && "
                          "nix config show trusted-public-keys"
                      )
                  ),
                  timeout=60,
              )
              assert "http://172.17.0.1:37517" in probe_partial, probe_partial
              assert NCPS_PUBKEY in probe_partial, probe_partial
              assert "172.17.0.1:37516" not in probe_partial, f"Expected non-Nix 37516 HTTP server to be ignored: {probe_partial!r}"

              machine.succeed(
                  "printf 'StoreDir: /nix/store\\nWantMassQuery: 1\\nPriority: 20\\n' > /tmp/mock-harmonia/nix-cache-info"
              )
              probe_both = machine.succeed(
                  as_desktop(
                      f"docker run --rm {explicit_env} {IMAGE_REF} bash -euo pipefail -c "
                      + q("nix config show substituters")
                  ),
                  timeout=60,
              )
              assert "http://172.17.0.1:37516" in probe_both, probe_both
              assert "http://172.17.0.1:37517" in probe_both, probe_both
          finally:
              machine.succeed("systemctl stop mock-harmonia-37516.service && rm -rf /tmp/mock-harmonia")

      with subtest("4. Verify 6-line Dockerfile thin UID=1234 GID=1235 derivation"):
          index_data = json.loads(machine.succeed(f"cat {q(OCI_DIR)}/index.json"))
          latest_digest = index_data["manifests"][0]["digest"]
          derived_key = hashlib.sha256(
              f"{latest_digest}:1234:1235".encode("utf-8")
          ).hexdigest()
          derived_tag = f"devcontainer-derived:{derived_key[:24]}"
          build_dir = "/tmp/derive-latest"
          dockerfile = (
              f"FROM {IMAGE_REF}\n"
              "USER root\n"
              "ARG DEV_UID=1000\n"
              "ARG DEV_GID=1000\n"
              'RUN /usr/bin/devcontainer-set-user-id --uid "$DEV_UID" --gid "$DEV_GID"\n'
              "ENV XDG_RUNTIME_DIR=/run/user/''${DEV_UID}\n"
              "USER vscode\n"
          )
          machine.succeed(
              f"rm -rf {build_dir} /tmp/work-derived && "
              f"mkdir -p {build_dir} /tmp/work-derived && "
              f"chown 1234:1235 /tmp/work-derived && "
              f"printf %s {q(dockerfile)} > {build_dir}/Dockerfile"
          )
          machine.succeed(
              as_desktop(
                  f"docker build -t {derived_tag} "
                  f"--build-arg DEV_UID=1234 --build-arg DEV_GID=1235 {build_dir}"
              ),
              timeout=900,
          )
          cname = "derived-latest"
          machine.succeed(
              as_desktop(
                  f"docker run -d --name {cname} -v /tmp/work-derived:/workspaces/work {derived_tag} sleep infinity"
              ),
              timeout=30,
          )
          try:
              derived_container_rev = machine.succeed(
                  as_desktop(
                      f"docker inspect {cname} --format '{{{{ index .Config.Labels \"org.opencontainers.image.revision\" }}}}'"
                  )
              ).strip()
              assert derived_container_rev == EXPECTED_REVISION, (
                  f"Expected derived container revision {EXPECTED_REVISION!r}, got {derived_container_rev!r}"
              )
              machine.succeed(
                  as_desktop(
                      f"docker exec {cname} bash -euo pipefail -c "
                      + q(
                          'test "$(id -un)" = vscode && '
                          'test "$(id -u)" = 1234 && '
                          'test "$(id -g)" = 1235 && '
                          'test "$XDG_RUNTIME_DIR" = /run/user/1234 && '
                          'test "$(stat -c %a "$XDG_RUNTIME_DIR")" = 700 && '
                          'echo owned-by-derived > /workspaces/work/probe.txt'
                      )
                  ),
                  timeout=30,
              )
              owner = machine.succeed("stat -c '%u:%g' /tmp/work-derived/probe.txt").strip()
              assert owner == "1234:1235", f"Expected 1234:1235 on host bind mount, got {owner!r}"
          finally:
              machine.succeed(as_desktop(f"docker rm -f {cname} && docker rmi {derived_tag}"))
              machine.succeed(f"rm -rf {build_dir} /tmp/work-derived")

      with subtest("5. Verify offline devpkg add/remove/add-lib/add-dev-lib in --network none"):
          machine.succeed(
              as_desktop(f"docker run -d --network none --name offline-devpkg {IMAGE_REF} sleep infinity"),
              timeout=30,
          )
          try:
              machine.succeed(
                  as_desktop(
                      "docker exec offline-devpkg bash -lc '! command -v patchelf >/dev/null 2>&1 && devpkg add patchelf'"
                  ),
                  timeout=120,
              )
              machine.succeed(
                  as_desktop("docker exec offline-devpkg bash -lc 'patchelf --version >/dev/null'"),
                  timeout=30,
              )
              machine.succeed(
                  as_desktop(
                      "docker exec offline-devpkg bash -lc 'devpkg remove patchelf && ! command -v patchelf >/dev/null 2>&1'"
                  ),
                  timeout=60,
              )

              machine.succeed(
                  as_desktop(
                      "docker exec offline-devpkg bash -euo pipefail -c "
                      + q(
                          "devpkg add-lib zlib && "
                          "devpkg add-dev-lib zlib && "
                          "test -e /home/vscode/.local/share/devpkg/runtime-libraries/profile/lib/libz.so && "
                          'test -f "$CPATH/zlib.h" && '
                          "pkg-config --exists zlib && "
                          "devpkg list-lib --json | jq -e '.elements | length == 1' >/dev/null && "
                          "devpkg list-dev-lib --json | jq -e '.elements | length == 1' >/dev/null && "
                          "devpkg remove-lib zlib && "
                          "devpkg remove-dev-lib zlib"
                      )
                  ),
                  timeout=120,
              )
          finally:
              machine.succeed(as_desktop("docker rm -f offline-devpkg"))

      with subtest("6. Verify unprivileged offline Nix build, GC survival, and offline devShell zero-download reuse"):
          machine.succeed(
              as_desktop(f"docker run -d --network none --name offline-nix {IMAGE_REF} sleep infinity"),
              timeout=30,
          )
          try:
              gc_script = f"""
    set -euo pipefail
    ephemeral_out=$(nix build --offline --impure --option auto-optimise-store true --print-out-paths -o /tmp/ephemeral-link --expr '
      derivation {{
        name = "ephemeral-offline-check";
        system = "x86_64-linux";
        builder = "{EXPECTED_PATHS["bash"]}";
        args = [ "-c" "echo offline-built > $out" ];
      }}
    ')
    test "$(cat "$ephemeral_out")" = "offline-built"
    test "$(stat -c %h "$ephemeral_out")" -eq 2
    nix profile add "$ephemeral_out"
    nix profile list --json | jq -e '.elements | length == 1' >/dev/null
    nix profile remove ephemeral-offline-check
    nix profile wipe-history
    rm -f /tmp/ephemeral-link
    nix-store --gc >/tmp/gc.log
    if [ -e "$ephemeral_out" ]; then
      echo "Expected unreferenced ephemeral build $ephemeral_out to be collected by GC" >&2
      exit 1
    fi
    for preserved in \
      {q(EXPECTED_PATHS["nixpkgs"])} \
      {q(EXPECTED_PATHS["rustOverlay"])} \
      {q(EXPECTED_PATHS["rustToolchain"])} \
      {q(EXPECTED_PATHS["gcc"])} \
      {q(EXPECTED_PATHS["go"])} \
      {q(EXPECTED_PATHS["nodejs"])} \
      {q(EXPECTED_PATHS["python3"])} \
      {q(EXPECTED_PATHS["stdenv"])}; do
      test -e "$preserved"
      nix path-info "$preserved" >/dev/null
    done
    """
              machine.succeed(
                  as_desktop("docker exec offline-nix bash -c " + q(gc_script)),
                  timeout=900,
              )

              sample_flake = f"""{{
      inputs = {{
        nixpkgs.url = "path:{EXPECTED_PATHS['nixpkgs']}";
        rust-overlay = {{
          url = "path:{EXPECTED_PATHS['rustOverlay']}";
          inputs.nixpkgs.follows = "nixpkgs";
        }};
      }};
      outputs = {{ self, nixpkgs, rust-overlay }}:
        let
          pkgs = import nixpkgs {{
            system = "x86_64-linux";
            overlays = [ rust-overlay.overlays.default ];
          }};
          rustToolchain = pkgs.rust-bin.selectLatestNightlyWith (toolchain:
            toolchain.minimal.override {{
              enableLibsecret = true;
              extensions = [ "rust-src" "rustfmt" "clippy" "rust-analyzer" ];
            }}
          );
        in {{
          devShells.x86_64-linux.default = pkgs.mkShell {{
            packages = [
              rustToolchain
              pkgs.gcc
              (pkgs.go_latest or pkgs.go)
            ];
          }};
        }};
    }}
    """
              devshell_script = f"""
    set -euo pipefail
    mkdir -p /workspaces/sample-project/src /workspaces/sample-project/cmd
    printf '%s' {q(sample_flake)} > /workspaces/sample-project/flake.nix
    cat <<'EOF' > /workspaces/sample-project/Cargo.toml
    [package]
    name = "sample_rust"
    version = "0.1.0"
    edition = "2021"
    EOF
    cat <<'EOF' > /workspaces/sample-project/src/main.rs
    fn main() {{
        println!("RUST_OFFLINE_OK");
    }}
    EOF
    cat <<'EOF' > /workspaces/sample-project/hello.c
    #include <stdio.h>
    int main(void) {{
        puts("C_OFFLINE_OK");
        return 0;
    }}
    EOF
    cat <<'EOF' > /workspaces/sample-project/cmd/go.mod
    module example.com/offlinego
    go 1.22
    EOF
    cat <<'EOF' > /workspaces/sample-project/cmd/main.go
    package main
    import "fmt"
    func main() {{
        fmt.Println("GO_OFFLINE_OK")
    }}
    EOF

    cd /workspaces/sample-project
    nix flake lock --offline
    nix develop --offline --command bash -euo pipefail -c '
      actual_rustc="$(readlink -f "$(command -v rustc)")"
      actual_gcc="$(readlink -f "$(command -v gcc)")"
      actual_go="$(readlink -f "$(command -v go)")"
      case "$actual_rustc" in
        {q(EXPECTED_PATHS["rustToolchain"])}/*) ;;
        *) echo "Unexpected rustc path: $actual_rustc" >&2; exit 1 ;;
      esac
      case "$actual_gcc" in
        {q(EXPECTED_PATHS["gcc"])}/*) ;;
        *) echo "Unexpected gcc path: $actual_gcc" >&2; exit 1 ;;
      esac
      case "$actual_go" in
        {q(EXPECTED_PATHS["go"])}/*) ;;
        *) echo "Unexpected go path: $actual_go" >&2; exit 1 ;;
      esac

      cargo build --offline
      test "$(./target/debug/sample_rust)" = "RUST_OFFLINE_OK"

      gcc hello.c -o hello_c
      test "$(./hello_c)" = "C_OFFLINE_OK"

      (cd cmd && go build -o hello_go . && test "$(./hello_go)" = "GO_OFFLINE_OK")
    '
    """
              machine.succeed(
                  as_desktop("docker exec offline-nix bash -c " + q(devshell_script)),
                  timeout=300,
              )
          finally:
              machine.succeed(as_desktop("docker rm -f offline-nix"))

      with subtest("7. Verify gVisor (--runtime=runsc), signed ncps single-path upload/substitute, and isolated prune-caches"):
          machine.succeed(
              as_desktop(
                  f"docker run --rm --runtime=runsc --network none {IMAGE_REF} bash -euo pipefail -c "
                  + q(
                      'test "$(id -un)" = vscode && '
                      'test "$(id -u)" = 1000 && '
                      'test -s /etc/machine-id'
                  )
              ),
              timeout=120,
          )

          runsc_nix_file = "\n".join(
              [
                  "{ idx }:",
                  "derivation {",
                  '  name = "runsc-nix-build-" + idx;',
                  '  system = "x86_64-linux";',
                  f'  builder = "{EXPECTED_PATHS["bash"]}";',
                  "  args = [",
                  '    "-c"',
                  r'    "printf \"runsc-ok-%s\\n\" \"$1\" > \"$out\""',
                  '    "--"',
                  "    idx",
                  "  ];",
                  "}",
              ]
          )
          runsc_build_script = f"""
    set -euo pipefail
    printf '%s' {q(runsc_nix_file)} > /tmp/runsc-build.nix
    for idx in 1 2 3 4 5; do
      out=$(nix build --offline --impure --print-out-paths --no-link --file /tmp/runsc-build.nix --argstr idx "$idx")
      test "$(cat "$out")" = "runsc-ok-$idx"
    done
    """
          machine.succeed(
              as_desktop(
                  f"docker run --rm --runtime=runsc --network none {IMAGE_REF} bash -c "
                  + q(runsc_build_script)
              ),
              timeout=180,
          )

          shared_drv_expr = "\n".join(
              [
                  "{ tag }:",
                  "derivation {",
                  '  name = "shared-cache-" + tag;',
                  '  system = "x86_64-linux";',
                  f'  builder = "{EXPECTED_PATHS["bash"]}";',
                  "  args = [",
                  '    "-c"',
                  f'    "printf \\"%s-%s\\\\n\\" \\"{EXPECTED_PATHS["bash"]}-shared-ok\\" \\"$1\\" > \\"$out\\""',
                  '    "--"',
                  "    tag",
                  "  ];",
                  "}",
              ]
          )

          def mk_writer_cmd(tag: str) -> str:
              return (
                  "set -euo pipefail; "
                  "grep -Fq 'post-build-hook' /home/vscode/.local/state/devcontainer/nix-local-cache.conf; "
                  f"printf '%s' {q(shared_drv_expr)} > /tmp/shared-drv.nix; "
                  f"for t in cross-runtime {tag}; do "
                  'out=$(nix build --impure --no-substitute --print-out-paths --no-link --file /tmp/shared-drv.nix --argstr tag "$t"); '
                  f'test "$(cat "$out")" = "{EXPECTED_PATHS["bash"]}-shared-ok-$t"; '
                  "done"
              )

          shared_subst_cmd = (
              "set -euo pipefail; "
              "conf=/home/vscode/.local/state/devcontainer/nix-local-cache.conf; "
              'test -f "$conf"; '
              '! grep -Fq "trusted=1" "$conf"; '
              '! grep -Fq "post-build-hook" "$conf"; '
              'test "$(nix config show require-sigs)" = true; '
              f"printf '%s' {q(shared_drv_expr)} > /tmp/shared-drv.nix; "
              "for t in cross-runtime runc runsc; do "
              'out=$(nix build --impure --substitute --max-jobs 0 --print-out-paths --no-link --file /tmp/shared-drv.nix --argstr tag "$t"); '
              f'test "$(cat "$out")" = "{EXPECTED_PATHS["bash"]}-shared-ok-$t"; '
              "done"
          )

          ncps_secret_key = _derive_ncps_secret_key()
          cache_label = f"devcontainers.shared-cache={uuid.uuid4().hex}"
          cache_run = f"docker run --rm --label {cache_label}"
          ncps_env = (
              "--dns 127.0.0.1 "
              "-e DEVCONTAINER_NIX_CACHE_DEBUG=1 "
              "-e DEVCONTAINER_SHARED_CACHE_ADDR=172.17.0.1:37517 "
              f"-e DEVCONTAINER_SHARED_CACHE_PUBKEY={q(NCPS_PUBKEY)}"
          )
          machine.succeed(
              "rm -rf /tmp/ncps-upload.key /tmp/shared-gomod /tmp/host-sentinel && "
              "mkdir -p /tmp/shared-gomod/example.com/v1 /tmp/host-sentinel && "
              f"printf '%s\\n' {q(ncps_secret_key)} > /tmp/ncps-upload.key && "
              "chown 1000:1000 /tmp/ncps-upload.key && "
              "chmod 0400 /tmp/ncps-upload.key && "
              "printf 'HOST_SECRET_INTACT\\n' > /tmp/host-sentinel/token && "
              "chmod 0600 /tmp/host-sentinel/token && "
              "dd if=/dev/zero of=/tmp/shared-gomod/example.com/v1/blob bs=1024 count=8 status=none && "
              "ln -s /tmp/host-sentinel/token /tmp/shared-gomod/example.com/v1/escape && "
              "chown -R 1000:1000 /tmp/shared-gomod && "
              "chmod 0555 /tmp/shared-gomod/example.com/v1"
          )
          try:
              runc_args = (
                  f"{ncps_env} -v /tmp/ncps-upload.key:/run/devcontainer-nix-upload.key:ro "
                  f"{IMAGE_REF} bash -c {q(mk_writer_cmd('runc'))}"
              )
              runsc_args = (
                  f"{ncps_env} -v /tmp/ncps-upload.key:/run/devcontainer-nix-upload.key:ro "
                  f"{IMAGE_REF} bash -c {q(mk_writer_cmd('runsc'))}"
              )
              concurrent_writers = f"""
    set -eu
    logs=$(mktemp -d)
    trap 'rm -rf "$logs"' EXIT
    {cache_run} {runc_args} >"$logs/runc" 2>&1 & p1=$!
    {cache_run} --runtime=runsc {runsc_args} >"$logs/runsc" 2>&1 & p2=$!
    runc=0; runsc=0
    wait "$p1" || runc=$?
    wait "$p2" || runsc=$?
    echo "Shared ncps cache writers: runc=$runc runsc=$runsc"
    if (( runc || runsc )); then
      tail -c 4096 "$logs/runc" "$logs/runsc"
      exit 1
    fi
    """
              rc, output = machine.execute(as_desktop(concurrent_writers) + " 2>&1", timeout=240)
              assert rc == 0, f"Shared ncps cache writers failed (exit {rc}):\n{output}"
              print(output.strip(), flush=True)

              machine.succeed(
                  as_desktop(
                      f"{cache_run} {ncps_env} {IMAGE_REF} bash -c {q(shared_subst_cmd)}"
                  ),
                  timeout=120,
              )

              prune_json = machine.succeed(
                  as_desktop(
                      f"{cache_run} --network none "
                      f"--entrypoint /usr/bin/devcontainer-runtime "
                      f"-v /tmp/shared-gomod:/home/vscode/.cache/go/pkg/mod "
                      f"{IMAGE_REF} prune-caches "
                      f"--pool-max-bytes 1024 --idle"
                  ),
                  timeout=120,
              ).strip()
              prune_data = json.loads(prune_json)
              assert "nix" not in prune_data["pools"], prune_data
              assert "go-mod" in prune_data["resetPools"], prune_data
              sentinel_text = machine.succeed("cat /tmp/host-sentinel/token").strip()
              assert sentinel_text == "HOST_SECRET_INTACT", sentinel_text
          finally:
              with runtime["cleanup_step"]("Cleaning up shared cache mounts"):
                  list_cache = as_desktop(f"docker ps -aq --no-trunc --filter label={cache_label}")
                  ids = machine.succeed(list_cache, timeout=30).split()
                  if ids:
                      # --rm can finish between listing and removal. Check what remains.
                      rc, output = machine.execute(as_desktop("docker rm -f " + shlex.join(ids)) + " 2>&1", timeout=30)
                      remaining = machine.succeed(list_cache, timeout=30).strip()
                      assert not remaining, f"Shared cache containers still present: {remaining} (docker rm exit {rc}): {output}"
                  machine.succeed("chmod -R u+w /tmp/shared-gomod 2>/dev/null || true; rm -rf /tmp/ncps-upload.key /tmp/shared-gomod /tmp/host-sentinel")
  '';
})
