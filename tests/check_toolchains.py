#!/usr/bin/env python3
"""Fast zero-VM check for shipped toolchains, Machine settings, and VS Code extensions."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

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

    summary = {
        "binariesVerified": binary_count,
        "extensionsVerified": extension_count,
        "serverRootsVerified": server_root_count,
    }
    print("TOOLCHAINS_CHECK_OK", json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
