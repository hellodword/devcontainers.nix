#!/usr/bin/env python3
"""Fast zero-VM check for shipped toolchains, OCI metadata labels, Machine settings, and extensions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

from compression import zstd

EXPECTED_EXTENSION_COUNT = 26

VERSION_CHECKS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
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
    ("codex", ("--version",), None),
    ("opencode", ("--version",), None),
    ("paseo", ("--version",), None),
    ("pi", ("--version",), None),
    ("agy", ("--version",), None),
)


def read_verified_json(oci_dir: Path, descriptor: dict) -> dict:
    digest = str(descriptor.get("digest") or "")
    assert digest.startswith("sha256:"), f"Unsupported digest: {digest!r}"
    blob = oci_dir / "blobs" / "sha256" / digest.split(":", 1)[1]
    assert blob.is_file(), f"Missing OCI blob: {blob}"
    raw = blob.read_bytes()
    assert len(raw) == descriptor["size"], (len(raw), descriptor["size"])
    actual_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    assert actual_digest == digest, (actual_digest, digest)
    return json.loads(raw.decode("utf-8"))


def check_toolchain_binaries(usr_root: Path) -> int:
    usr_bin = usr_root / "usr" / "bin"
    assert usr_bin.is_dir(), f"Missing {usr_bin}"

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

        for binary, flags, needle in VERSION_CHECKS:
            exe = usr_bin / binary
            assert exe.exists() and os.access(exe, os.X_OK), (
                f"Expected executable {exe}"
            )
            res = subprocess.run(
                [str(exe), *flags],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            combined = f"{res.stdout}\n{res.stderr}".strip()
            assert res.returncode == 0, (
                f"{binary} {' '.join(flags)} failed with exit {res.returncode}: {combined}"
            )
            if needle is not None:
                assert needle.lower() in combined.lower(), (
                    f"Expected {needle!r} in {binary} output, got: {combined!r}"
                )

    return len(VERSION_CHECKS)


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


def check_labels_and_machine_settings(
    *,
    oci_dir: Path,
    filesystem_root: Path,
    usr_root: Path,
    cache_layout_path: Path,
    server_roots: list[str],
) -> int:
    expected_cache_layout = json.loads(cache_layout_path.read_text(encoding="utf-8"))
    expected_mounts = expected_cache_layout.get("mounts") or []
    expected_mount_count = len(expected_mounts)
    assert expected_mount_count > 0, "Expected non-empty mounts in cache-layout.json"

    index = json.loads((oci_dir / "index.json").read_text(encoding="utf-8"))
    manifests = index.get("manifests") or []
    latest_desc = next(
        (
            desc
            for desc in manifests
            if (desc.get("annotations") or {}).get("org.opencontainers.image.ref.name")
            == "latest"
        ),
        None,
    )
    assert latest_desc is not None, f"Missing latest manifest in {oci_dir}/index.json"

    manifest = read_verified_json(oci_dir, latest_desc)
    cfg_doc = read_verified_json(oci_dir, manifest["config"])
    labels = (cfg_doc.get("config") or {}).get("Labels") or {}

    raw_meta = labels.get("devcontainer.metadata") or ""
    assert raw_meta != "", "Missing devcontainer.metadata label"
    meta_list = json.loads(raw_meta)
    assert isinstance(meta_list, list) and len(meta_list) == 1, meta_list
    meta = meta_list[0]
    assert meta.get("init") is True, meta
    assert meta.get("overrideCommand") is True, meta
    assert meta.get("remoteUser") == "vscode", meta
    assert meta.get("containerUser") == "vscode", meta
    assert meta.get("updateRemoteUserUID") is False, meta
    assert meta.get("privileged") is False, meta
    assert meta.get("securityOpt") == ["label=disable"], meta
    assert meta.get("userEnvProbe") == "loginInteractiveShell", meta
    assert meta.get("postCreateCommand") == {
        "devcontainer-tasks": "devcontainer-task-runner run postCreate"
    }, meta
    assert meta.get("postStartCommand") == {
        "devcontainer-tasks": "devcontainer-task-runner run postStart"
    }, meta

    raw_layout = labels.get("devcontainers.nix.cache-layout") or ""
    assert raw_layout != "", "Missing devcontainers.nix.cache-layout label"
    label_layout = json.loads(raw_layout)
    assert label_layout == expected_cache_layout, (
        "OCI label devcontainers.nix.cache-layout differs from data/cache-layout.json"
    )
    assert len(label_layout.get("mounts") or []) == expected_mount_count, label_layout

    assert len(server_roots) == 3, f"Expected 3 serverRoots, got {server_roots}"
    expected_tar_targets: dict[str, str] = {}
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
        fs_text = fs_settings.read_text(encoding="utf-8")
        verify_settings_payload(fs_text, usr_root, str(fs_settings))
        expected_tar_targets[rel_settings] = fs_text

    top_layer = manifest["layers"][-1]
    top_blob = oci_dir / "blobs" / "sha256" / top_layer["digest"].split(":", 1)[1]
    seen_tar_settings: set[str] = set()
    with (
        top_blob.open("rb") as raw_fh,
        zstd.ZstdFile(raw_fh, mode="rb") as zf,
        tarfile.open(fileobj=zf, mode="r|") as archive,
    ):
        for member in archive:
            norm_name = "/".join(
                part for part in member.name.split("/") if part and part != "."
            )
            if norm_name in expected_tar_targets:
                assert member.isfile(), (
                    f"Expected regular file in OCI top layer for {norm_name}"
                )
                tar_mode = member.mode & 0o7777
                assert tar_mode == 0o444, (
                    f"Expected OCI tar mode 0444 for {norm_name}, got {oct(tar_mode)}"
                )
                assert (member.uid, member.gid) == (0, 0), (
                    f"Expected root:root (0:0) ownership on {norm_name}, got {(member.uid, member.gid)}"
                )
                extracted = archive.extractfile(member)
                assert extracted is not None
                tar_text = extracted.read().decode("utf-8")
                assert tar_text == expected_tar_targets[norm_name], (
                    f"OCI top layer {norm_name} differs from filesystemRoot"
                )
                seen_tar_settings.add(norm_name)

    missing_tar = sorted(set(expected_tar_targets) - seen_tar_settings)
    assert not missing_tar, (
        f"Missing Machine/settings.json in OCI top layer: {missing_tar}"
    )
    return expected_mount_count


def check_extensions(
    *,
    usr_root: Path,
    server_roots: list[str],
    extension_store_paths: list[str],
) -> int:
    assert len(extension_store_paths) == EXPECTED_EXTENSION_COUNT, (
        f"Expected {EXPECTED_EXTENSION_COUNT} extensionStorePaths, got {len(extension_store_paths)}"
    )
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
    parser.add_argument("--filesystem-root", type=Path, required=True)
    parser.add_argument("--oci-dir", type=Path, required=True)
    parser.add_argument("--cache-layout", type=Path, required=True)
    parser.add_argument("--server-roots-json", required=True)
    parser.add_argument("--extension-store-paths-json", required=True)
    args = parser.parse_args(argv)

    server_roots = json.loads(args.server_roots_json)
    extension_store_paths = json.loads(args.extension_store_paths_json)

    binary_count = check_toolchain_binaries(args.usr_root)
    mount_count = check_labels_and_machine_settings(
        oci_dir=args.oci_dir,
        filesystem_root=args.filesystem_root,
        usr_root=args.usr_root,
        cache_layout_path=args.cache_layout,
        server_roots=server_roots,
    )
    extension_count = check_extensions(
        usr_root=args.usr_root,
        server_roots=server_roots,
        extension_store_paths=extension_store_paths,
    )

    summary = {
        "binariesVerified": binary_count,
        "cacheMountsVerified": mount_count,
        "extensionsVerified": extension_count,
        "serverRootsVerified": len(server_roots),
    }
    print("TOOLCHAINS_CHECK_OK", json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
