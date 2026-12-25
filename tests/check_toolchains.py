#!/usr/bin/env python3
"""Fast zero-VM check for shipped toolchains, Machine settings, and VS Code extensions."""

from __future__ import annotations

import argparse
import errno
import importlib.machinery
import importlib.util
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

TOOLCHAIN_CHECKS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("gcc", ("--version",), None),
    ("ccache", ("--version",), None),
    ("cmake", ("--version",), None),
    ("ninja", ("--version",), None),
    ("go", ("version",), None),
    ("gopls", ("version",), None),
    ("rustc", ("--version",), "nightly"),
    ("cargo", ("--version",), None),
    ("rust-analyzer", ("--version",), None),
    ("python3", ("--version",), None),
    ("uv", ("--version",), None),
    ("ruff", ("--version",), None),
    ("node", ("--version",), None),
    ("npm", ("--version",), None),
    ("pnpm", ("--version",), None),
    ("eslint", ("--version",), None),
    ("nixd", ("--version",), None),
    ("nixfmt", ("--version",), None),
    ("shellcheck", ("--version",), None),
    ("shfmt", ("--version",), None),
    ("taplo", ("--version",), None),
    ("protoc", ("--version",), None),
    ("buf", ("--version",), None),
    ("wayland-info", ("--help",), None),
)


def check_toolchain_binaries(usr_root: Path, cli_checks: list[list[str]]) -> int:
    usr_bin = usr_root / "usr" / "bin"
    assert usr_bin.is_dir(), f"Missing {usr_bin}"
    checks = [
        *TOOLCHAIN_CHECKS,
        *((binary, tuple(flags), None) for binary, *flags in cli_checks),
    ]

    with tempfile.TemporaryDirectory(prefix="devcontainers-toolchains-") as tmp:
        root = Path(tmp)
        home = root / "home"
        config_home = root / "config"
        cache_home = root / "cache"
        data_home = root / "data"
        state_home = root / "state"
        runtime_dir = root / "run"
        for directory in (
            home,
            config_home,
            cache_home,
            data_home,
            state_home,
            runtime_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        runtime_dir.chmod(0o700)

        env = {
            "PATH": str(usr_bin),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config_home),
            "XDG_CACHE_HOME": str(cache_home),
            "XDG_DATA_HOME": str(data_home),
            "XDG_STATE_HOME": str(state_home),
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "RUSTUP_HOME": str(data_home / "rustup"),
            "CARGO_HOME": str(data_home / "cargo"),
            "GOPATH": str(data_home / "go"),
            "GOCACHE": str(cache_home / "go-build"),
            "COREPACK_HOME": str(cache_home / "corepack"),
            "PNPM_HOME": str(data_home / "pnpm"),
            "DO_NOT_TRACK": "true",
            "GOTELEMETRY": "off",
            "GOTOOLCHAIN": "local",
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
        }

        for binary, flags, needle in checks:
            command = shlex.join([binary, *flags])
            assert Path(binary).name == binary, (
                f"Expected a /usr/bin command: {command}"
            )
            exe = usr_bin / binary
            assert exe.exists() and os.access(exe, os.X_OK), (
                f"Expected executable {exe} for {command}"
            )
            try:
                res = subprocess.run(
                    [str(exe), *flags],
                    cwd=root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    timeout=30,
                )
            except subprocess.TimeoutExpired as error:
                raise AssertionError(
                    f"{command} timed out: stdout={error.stdout!r}, stderr={error.stderr!r}"
                ) from error
            combined = f"{res.stdout}\n{res.stderr}".strip()
            assert res.returncode == 0, (
                f"{command} failed with exit {res.returncode}: {combined}"
            )
            if needle is not None:
                assert needle.lower() in combined.lower(), (
                    f"Expected {needle!r} in {binary} output, got: {combined!r}"
                )

    return len({binary for binary, _, _ in checks})


def verify_settings_payload(raw_text: str, usr_root: Path, label: str) -> None:
    settings = json.loads(raw_text)
    assert isinstance(settings, dict), f"Expected JSON object in {label}"
    expected_keys = {
        "rust-analyzer.server.path": "/usr/bin/rust-analyzer",
        "nix.serverPath": "/usr/bin/nixd",
    }
    for key, expected_path in expected_keys.items():
        actual = settings.get(key)
        assert actual == expected_path, (
            f"{label}: expected {key}={expected_path!r}, got {actual!r}"
        )
        mapped = usr_root / expected_path.lstrip("/")
        assert mapped.exists() and os.access(mapped, os.X_OK), (
            f"{label}: {key} target {mapped} is not executable"
        )


def check_machine_settings(
    *,
    filesystem_root: Path,
    usr_root: Path,
    server_roots: list[str],
) -> int:
    for root in server_roots:
        rel_settings = f"{root.lstrip('/')}/data/Machine/settings.json"
        fs_settings = filesystem_root / rel_settings
        assert fs_settings.is_file() and not fs_settings.is_symlink(), (
            f"Missing Machine/settings.json in filesystemRoot: {fs_settings}"
        )
        fs_mode = fs_settings.stat().st_mode & 0o7777
        assert fs_mode == 0o444, (
            f"Expected mode 0444 on {fs_settings}, got {oct(fs_mode)}"
        )
        verify_settings_payload(
            fs_settings.read_text(encoding="utf-8"), usr_root, str(fs_settings)
        )
    nix_conf_path = filesystem_root / "etc" / "nix" / "nix.conf"
    assert nix_conf_path.is_file(), f"Missing {nix_conf_path}"
    include_lines = [
        line.strip()
        for line in nix_conf_path.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("!include ")
    ]
    assert include_lines == [
        "!include /home/vscode/.local/state/devcontainer/nix-local-cache.conf"
    ], include_lines

    return len(server_roots)


def check_extensions(
    *,
    usr_root: Path,
    server_roots: list[str],
    extension_store_paths: list[str],
) -> int:
    assert len(set(extension_store_paths)) == len(extension_store_paths), (
        "Duplicate entries in extensionStorePaths"
    )

    manifest_file = usr_root / "usr" / "share" / "devcontainer" / "extensions.json"
    assert manifest_file.is_file(), f"Missing {manifest_file}"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest.get("extensionStorePaths") == extension_store_paths, (
        "extensions.json extensionStorePaths mismatch"
    )
    assert manifest.get("projectionTargets") == [
        f"{root}/extensions" for root in server_roots
    ], f"Unexpected projectionTargets in extensions.json: {manifest}"

    for raw_ext_path in extension_store_paths:
        ext_dir = Path(raw_ext_path)
        pkg_json = ext_dir / "package.json"
        assert ext_dir.is_dir(), f"Missing extension directory: {ext_dir}"
        assert pkg_json.is_file(), f"Missing package.json in {ext_dir}"
        pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
        assert isinstance(pkg, dict), f"Invalid package.json object in {pkg_json}"
        for field in ("name", "publisher", "version"):
            val = pkg.get(field)
            assert isinstance(val, str) and val.strip() != "", (
                f"Missing or empty {field!r} in {pkg_json}"
            )

    return len(extension_store_paths)


def _load_python_script(module_name: str, script_path: Path) -> Any:
    loader = importlib.machinery.SourceFileLoader(module_name, str(script_path))
    spec = importlib.util.spec_from_loader(module_name, loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_devpkg(usr_root: Path) -> None:
    devpkg = _load_python_script("devpkg_test", usr_root / "usr" / "bin" / "devpkg")
    sys_name = devpkg.SYSTEM

    profile_data = {
        "elements": {
            "pytest": {
                "attrPath": f"legacyPackages.{sys_name}.python311Packages.pytest"
            },
            "ripgrep": {"attrPath": f"legacyPackages.{sys_name}.ripgrep"},
            "nested": {
                "attrPath": f"legacyPackages.{sys_name}.extra.python312Packages.pytest"
            },
        }
    }
    # Qualified attribute requests must not match another package set via bare leaf fallback.
    assert devpkg.profile_matches(profile_data, "python312Packages.pytest") == []
    assert (
        devpkg.profile_matches(profile_data, "nixpkgs#python312Packages.pytest") == []
    )
    assert devpkg.profile_matches(profile_data, "python311Packages.pytest") == [
        "pytest"
    ]
    assert devpkg.profile_matches(profile_data, "nixpkgs#python311Packages.pytest") == [
        "pytest"
    ]
    # Unqualified requests retain leaf matching across package sets.
    assert devpkg.profile_matches(profile_data, "pytest") == ["nested", "pytest"]
    assert devpkg.profile_matches(profile_data, "ripgrep") == ["ripgrep"]

    key_only_data = {
        "elements": {
            "python312Packages.pytest": {"attrPath": ""},
            "pytest": {
                "attrPath": f"legacyPackages.{sys_name}.python311Packages.pytest"
            },
        }
    }
    assert devpkg.profile_matches(key_only_data, "python312Packages.pytest") == [
        "python312Packages.pytest"
    ]

    # eval_package_scope passes ref/parent/system via --argstr and resists ${...} injection.
    payload = '${builtins.abort "injected"}'
    recorded_args: list[list[str]] = []
    orig_nix_run = devpkg.nix_run
    orig_symlink = devpkg.NIXPKGS_SYMLINK

    with tempfile.TemporaryDirectory(prefix="devpkg-scope-") as tmp:
        root = Path(tmp)
        flake_dir = root / "fake-nixpkgs"
        flake_dir.mkdir()
        (flake_dir / "flake.nix").write_text(
            f"""{{
  outputs = {{ self }}: {{
    legacyPackages.{sys_name} = {{
      hello = 1;
      python3Packages = {{
        pytest = 1;
        requests = 2;
      }};
    }};
  }};
}}
""",
            encoding="utf-8",
        )
        flake_link = root / "nixpkgs-link"
        os.symlink(flake_dir, flake_link)
        devpkg.NIXPKGS_SYMLINK = flake_link

        def spy_nix_run(args: list[str], *, capture: bool = False, stderr=None):
            recorded_args.append(list(args))
            return subprocess.CompletedProcess(args, 0, "[]", "")

        devpkg.nix_run = spy_nix_run
        try:
            assert devpkg.eval_package_scope(payload) == []
        finally:
            devpkg.nix_run = orig_nix_run

        assert len(recorded_args) == 1
        argv = recorded_args[0]
        assert "--argstr" in argv
        parent_idx = argv.index("parent")
        assert argv[parent_idx - 1] == "--argstr"
        assert argv[parent_idx + 1] == payload
        expr_idx = argv.index("--expr")
        assert payload not in argv[expr_idx + 1]

        # Exercise real nix eval with isolated state dirs against the synthetic flake.
        nix_state = root / "nix-state"
        nix_log = root / "nix-log"
        nix_conf = root / "nix-conf"
        for d in (nix_state, nix_log, nix_conf):
            d.mkdir(parents=True)
        (nix_conf / "nix.conf").write_text(
            "sandbox = false\nexperimental-features = nix-command flakes\n",
            encoding="utf-8",
        )
        saved_env = {
            k: os.environ.get(k)
            for k in ("NIX_STATE_DIR", "NIX_LOG_DIR", "NIX_CONF_DIR", "NIX_REMOTE")
        }
        os.environ["NIX_STATE_DIR"] = str(nix_state)
        os.environ["NIX_LOG_DIR"] = str(nix_log)
        os.environ["NIX_CONF_DIR"] = str(nix_conf)
        os.environ.pop("NIX_REMOTE", None)
        try:
            assert devpkg.eval_package_scope("") == ["hello", "python3Packages"]
            assert devpkg.eval_package_scope("python3Packages") == [
                "pytest",
                "requests",
            ]
            assert devpkg.eval_package_scope(payload) == []
        finally:
            devpkg.NIXPKGS_SYMLINK = orig_symlink
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def check_set_user_id(usr_root: Path) -> None:
    set_uid = _load_python_script(
        "devcontainer_set_user_id_test",
        usr_root / "usr" / "bin" / "devcontainer-set-user-id",
    )

    # Transient ENOENT is ignored; non-ENOENT traversal errors raise ApplyError.
    set_uid._walk_error(FileNotFoundError(errno.ENOENT, "vanished", "/tmp/gone"))
    try:
        set_uid._walk_error(PermissionError(errno.EACCES, "denied", "/tmp/locked"))
    except set_uid.ApplyError:
        pass
    else:
        raise AssertionError("Expected ApplyError for PermissionError in _walk_error")

    with tempfile.TemporaryDirectory(prefix="set-user-id-") as tmp:
        root = Path(tmp)
        passwd_text = (
            "root:x:0:0:root:/root:/bin/bash\n"
            "vscode:x:1000:1000:vscode:/home/vscode:/bin/bash\n"
            "nobody:x:65534:65534:nobody:/var/empty:/usr/bin/nologin\n"
        )
        group_text = "root:x:0:\nvscode:x:1000:vscode\nnogroup:x:65534:\n"
        (root / "etc").mkdir()
        passwd_path = root / "etc" / "passwd"
        group_path = root / "etc" / "group"
        passwd_path.write_text(passwd_text, encoding="utf-8")
        group_path.write_text(group_text, encoding="utf-8")

        home_locked = root / "home" / "vscode" / "locked"
        nix_locked = root / "nix" / "var" / "nix" / "locked"
        for d in (
            home_locked,
            root / "var" / "lib" / "devcontainer",
            root / "var" / "cache" / "devcontainer-nix",
            root / "run" / "user" / "1000",
            root / "nix" / "store" / ".links",
            nix_locked,
            root / "nix" / "var" / "log" / "nix",
        ):
            d.mkdir(parents=True, exist_ok=True)
        (home_locked / "file.txt").write_text("x", encoding="utf-8")
        (nix_locked / "db").write_text("y", encoding="utf-8")

        orig_mounts = set_uid.state.mount_points
        orig_chown = os.chown
        set_uid.state.mount_points = lambda: set()
        os.chown = lambda *args, **kwargs: None
        try:
            # 1. Unreadable directory under /home/vscode aborts chown_matching_tree before account writes.
            os.chmod(home_locked, 0o000)
            try:
                set_uid.set_user_id(root, 1234, 1235)
            except set_uid.ApplyError:
                pass
            else:
                raise AssertionError(
                    "Expected ApplyError for unreadable dir in chown_matching_tree"
                )
            assert passwd_path.read_text(encoding="utf-8") == passwd_text
            assert group_path.read_text(encoding="utf-8") == group_text
            os.chmod(home_locked, 0o700)

            # 2. Unreadable directory under /nix/var/nix aborts chown_tree before account writes.
            os.chmod(nix_locked, 0o000)
            try:
                set_uid.set_user_id(root, 1234, 1235)
            except set_uid.ApplyError:
                pass
            else:
                raise AssertionError(
                    "Expected ApplyError for unreadable dir in chown_tree"
                )
            assert passwd_path.read_text(encoding="utf-8") == passwd_text
            assert group_path.read_text(encoding="utf-8") == group_text
            os.chmod(nix_locked, 0o700)

            # 3. Once readable, set_user_id succeeds and updates /etc/passwd and /etc/group.
            set_uid.set_user_id(root, 1234, 1235)
            assert ":1234:1235:" in passwd_path.read_text(encoding="utf-8")
            assert "vscode:x:1235:vscode" in group_path.read_text(encoding="utf-8")
        finally:
            os.chmod(home_locked, 0o700)
            os.chmod(nix_locked, 0o700)
            set_uid.state.mount_points = orig_mounts
            os.chown = orig_chown


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usr-root", type=Path, required=True)
    parser.add_argument("--cli-checks-json", type=json.loads, default="[]")
    parser.add_argument("--filesystem-root", type=Path, required=True)
    parser.add_argument("--server-roots-json", required=True)
    parser.add_argument("--extension-store-paths-json", required=True)
    args = parser.parse_args(argv)

    server_roots = json.loads(args.server_roots_json)
    extension_store_paths = json.loads(args.extension_store_paths_json)

    binary_count = check_toolchain_binaries(args.usr_root, args.cli_checks_json)
    server_root_count = check_machine_settings(
        filesystem_root=args.filesystem_root,
        usr_root=args.usr_root,
        server_roots=server_roots,
    )
    extension_count = check_extensions(
        usr_root=args.usr_root,
        server_roots=server_roots,
        extension_store_paths=extension_store_paths,
    )
    check_devpkg(args.usr_root)
    check_set_user_id(args.usr_root)

    summary = {
        "binariesVerified": binary_count,
        "extensionsVerified": extension_count,
        "serverRootsVerified": server_root_count,
    }
    print("TOOLCHAINS_CHECK_OK", json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
