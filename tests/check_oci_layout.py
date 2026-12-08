#!/usr/bin/env python3
"""Validate OCI layout invariants, zstd layer budgets, merged rootfs, and Nix DB parity."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import tarfile
import tempfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from compression import zstd

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_LAYER_BYTES = 8 * 1024 * 1024 * 1024
MIN_LAYER_COUNT = 45
MAX_LAYER_COUNT = 95
ZSTD_LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+zstd"

ALLOWED_TOP_LAYER_ROOTS = {
    "bin",
    "etc",
    "home",
    "include",
    "lib",
    "lib64",
    "libexec",
    "nix",
    "root",
    "run",
    "sbin",
    "share",
    "tmp",
    "usr",
    "var",
    "workspaces",
}

REQUIRED_COMMANDS = {
    "adb",
    "agy",
    "bash",
    "buf",
    "cargo",
    "ccache",
    "cmake",
    "codex",
    "curl",
    "devcontainer-entrypoint",
    "devcontainer-gui-env",
    "devcontainer-runtime",
    "devcontainer-set-user-id",
    "devcontainer-task-runner",
    "devpkg",
    "docker",
    "eslint",
    "fd",
    "gcc",
    "git",
    "go",
    "gopls",
    "gpg",
    "idevice_id",
    "jq",
    "just",
    "ninja",
    "nix",
    "nixd",
    "nixfmt",
    "node",
    "npm",
    "opencode",
    "paseo",
    "pi",
    "pnpm",
    "prettier",
    "protoc",
    "python3",
    "rg",
    "ruff",
    "rust-analyzer",
    "rustc",
    "rustup",
    "shellcheck",
    "shfmt",
    "ssh",
    "taplo",
    "uv",
    "wayland-info",
}

EXPECTED_PATH = (
    "/home/vscode/.local/share/devcontainer/bin:"
    "/home/vscode/.local/share/nix-profile/bin:"
    "/home/vscode/.nix-profile/bin:"
    "/home/vscode/.local/share/cargo/bin:"
    "/home/vscode/.local/share/go/bin:"
    "/home/vscode/.local/share/uv/bin:"
    "/home/vscode/.local/share/python/bin:"
    "/home/vscode/.local/share/pnpm:"
    "/usr/local/bin:"
    "/usr/bin"
)

ISOLATED_PROJECT_ENV_KEYS = {
    "MYPY_CACHE_DIR",
    "PYTHONPYCACHEPREFIX",
}

DEFAULT_SERVER_ROOTS: tuple[str, ...] = (
    "/home/vscode/.vscode-server",
    "/home/vscode/.vscode-server-insiders",
    "/home/vscode/.vscode-remote",
)


@dataclass(frozen=True)
class VfsNode:
    kind: str  # "dir" | "file" | "symlink"
    uid: int
    gid: int
    mode: int
    size: int = 0
    linkname: str = ""
    explicit: bool = True


class HashingReader:
    """File-like wrapper recording byte count and SHA-256 digest while streaming."""

    def __init__(self, raw) -> None:
        self._raw = raw
        self._hash = hashlib.sha256()
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self._hash.update(chunk)
            self.bytes_read += len(chunk)
        return chunk

    def digest(self) -> str:
        return "sha256:" + self._hash.hexdigest()


def blob_path(oci_dir: Path, digest: str) -> Path:
    if not digest.startswith("sha256:"):
        raise AssertionError(f"Unsupported digest algorithm: {digest}")
    hex_digest = digest.split(":", 1)[1]
    path = oci_dir / "blobs" / "sha256" / hex_digest
    if not path.is_file():
        raise AssertionError(f"Missing blob file: {path}")
    return path


def read_verified_json(oci_dir: Path, descriptor: dict) -> dict:
    path = blob_path(oci_dir, descriptor["digest"])
    raw = path.read_bytes()
    actual_size = len(raw)
    if actual_size != descriptor["size"]:
        raise AssertionError(
            f"Size mismatch for {descriptor['digest']}: {actual_size} != {descriptor['size']}"
        )
    actual_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if actual_digest != descriptor["digest"]:
        raise AssertionError(
            f"Digest mismatch: {actual_digest} != {descriptor['digest']}"
        )
    return json.loads(raw.decode("utf-8"))


def parse_env_list(env_list: list[str]) -> dict[str, str]:
    parsed = {}
    for entry in env_list:
        if "=" not in entry:
            raise AssertionError(f"Malformed Env entry: {entry!r}")
        key, val = entry.split("=", 1)
        parsed[key] = val
    return parsed


def home_ancestors(target: str) -> set[tuple[str, ...]]:
    prefix = "/home/vscode/"
    if not target.startswith(prefix):
        return set()
    parts = [p for p in target[len(prefix) :].split("/") if p]
    return {("home", "vscode", *parts[:idx]) for idx in range(1, len(parts))}


def normalize_tar_parts(name: str) -> tuple[str, ...]:
    parts = tuple(p for p in name.split("/") if p and p != ".")
    if ".." in parts:
        raise AssertionError(f"Unexpected parent traversal in tar entry: {name!r}")
    return parts


def ensure_implicit_parents(
    vfs: dict[tuple[str, ...], VfsNode],
    parts: tuple[str, ...],
) -> None:
    for idx in range(1, len(parts)):
        anc = parts[:idx]
        if anc not in vfs:
            vfs[anc] = VfsNode(kind="dir", uid=0, gid=0, mode=0o755, explicit=False)


def remove_subtree(
    vfs: dict[tuple[str, ...], VfsNode],
    prefix: tuple[str, ...],
    *,
    include_self: bool,
) -> None:
    plen = len(prefix)
    to_delete = [
        key
        for key in vfs
        if (include_self and key == prefix)
        or (len(key) > plen and key[:plen] == prefix)
    ]
    for key in to_delete:
        del vfs[key]


def resolve_vfs(
    vfs: dict[tuple[str, ...], VfsNode],
    path_str: str,
    *,
    follow_final: bool = True,
    max_hops: int = 40,
) -> tuple[tuple[str, ...], VfsNode] | None:
    cur: list[str] = []
    queue: deque[str] = deque(p for p in path_str.split("/") if p and p != ".")
    hops = 0
    while queue:
        seg = queue.popleft()
        if seg == ".":
            continue
        if seg == "..":
            if cur:
                cur.pop()
            continue
        cand = (*cur, seg)
        node = vfs.get(cand)
        if node is None:
            return None
        if node.kind == "symlink" and (queue or follow_final):
            hops += 1
            if hops > max_hops:
                raise AssertionError(f"Symlink loop while resolving {path_str!r}")
            if node.linkname.startswith("/"):
                cur = []
            for target_part in reversed(
                [p for p in node.linkname.split("/") if p and p != "."]
            ):
                queue.appendleft(target_part)
        else:
            if queue and node.kind != "dir":
                return None
            cur.append(seg)

    final_key = tuple(cur)
    if not final_key:
        return (), VfsNode(kind="dir", uid=0, gid=0, mode=0o755)
    final_node = vfs.get(final_key)
    if final_node is None:
        return None
    return final_key, final_node


def stream_and_merge_layers(
    oci_dir: Path,
    layers: list[dict],
    diff_ids: list[str],
    sqlite_dest: Path,
    *,
    server_roots: tuple[str, ...] = DEFAULT_SERVER_ROOTS,
) -> tuple[dict[tuple[str, ...], VfsNode], set[str], dict[str, str]]:
    vfs: dict[tuple[str, ...], VfsNode] = {}
    seen_store_roots: set[str] = set()
    found_sqlite = False
    nix_conf: str | None = None
    top_machine_settings: dict[str, str] = {}
    settings_targets = {
        normalize_tar_parts(
            f"{root}/data/Machine/settings.json"
        ): f"{root}/data/Machine/settings.json"
        for root in server_roots
    }
    top_idx = len(layers) - 1

    for idx, layer in enumerate(layers):
        media_type = layer.get("mediaType", "")
        assert media_type == ZSTD_LAYER_MEDIA_TYPE, (
            f"Layer {idx} unexpected mediaType: {media_type!r}"
        )
        expected_size = int(layer["size"])
        assert 0 < expected_size <= MAX_LAYER_BYTES, (
            f"Layer {idx} ({layer['digest']}) size {expected_size} out of budget"
        )

        layer_file = blob_path(oci_dir, layer["digest"])
        layer_store_roots: set[str] = set()
        is_top = idx == top_idx

        with layer_file.open("rb") as raw_fh:
            compressed_reader = HashingReader(raw_fh)
            with zstd.ZstdFile(compressed_reader, mode="rb") as zf:
                uncompressed_reader = HashingReader(zf)
                with tarfile.open(fileobj=uncompressed_reader, mode="r|") as archive:
                    for member in archive:
                        parts = normalize_tar_parts(member.name)
                        if not parts:
                            continue

                        if is_top:
                            assert parts[0] in ALLOWED_TOP_LAYER_ROOTS, (
                                f"Unexpected root entry in top customization layer: {member.name!r}"
                            )
                            if (
                                len(parts) >= 3
                                and parts[0] == "nix"
                                and parts[1] == "store"
                            ):
                                assert parts[2] == ".links", (
                                    f"Ordinary /nix/store path leaked into top customization layer: {member.name!r}"
                                )
                        else:
                            assert parts[0] == "nix", (
                                f"Unexpected non-nix entry in store layer {idx}: {member.name!r}"
                            )
                            if (
                                len(parts) >= 3
                                and parts[1] == "store"
                                and parts[2] != ".links"
                            ):
                                store_entry = parts[2]
                                assert (
                                    len(store_entry) > 33 and store_entry[32] == "-"
                                ), (
                                    f"Malformed /nix/store entry in layer {idx}: {member.name!r}"
                                )
                                layer_store_roots.add(f"/nix/store/{store_entry}")

                        leaf = parts[-1]
                        parent = parts[:-1]
                        if leaf == ".wh..wh..opq":
                            ensure_implicit_parents(vfs, parts)
                            remove_subtree(vfs, parent, include_self=False)
                            continue
                        if leaf.startswith(".wh."):
                            wh_target = (*parent, leaf[4:])
                            remove_subtree(vfs, wh_target, include_self=True)
                            continue

                        ensure_implicit_parents(vfs, parts)
                        existing = vfs.get(parts)
                        if (
                            existing is not None
                            and existing.kind == "dir"
                            and not member.isdir()
                        ):
                            remove_subtree(vfs, parts, include_self=True)
                        elif (
                            existing is not None
                            and existing.kind != "dir"
                            and member.isdir()
                        ):
                            del vfs[parts]

                        if is_top and parts in settings_targets:
                            assert member.isfile(), (
                                f"Expected regular file in OCI top layer for {settings_targets[parts]}, got {member.type!r}"
                            )

                        mode_bits = member.mode & 0o7777
                        if member.isdir():
                            vfs[parts] = VfsNode(
                                kind="dir",
                                uid=member.uid,
                                gid=member.gid,
                                mode=mode_bits,
                            )
                        elif member.issym():
                            vfs[parts] = VfsNode(
                                kind="symlink",
                                uid=member.uid,
                                gid=member.gid,
                                mode=mode_bits,
                                linkname=member.linkname,
                            )
                        elif member.islnk():
                            link_parts = normalize_tar_parts(member.linkname)
                            resolved = resolve_vfs(
                                vfs, "/" + "/".join(link_parts), follow_final=False
                            )
                            assert resolved is not None, (
                                f"Hardlink {member.name!r} -> {member.linkname!r} target missing in VFS"
                            )
                            vfs[parts] = resolved[1]
                        elif member.isfile():
                            vfs[parts] = VfsNode(
                                kind="file",
                                uid=member.uid,
                                gid=member.gid,
                                mode=mode_bits,
                                size=member.size,
                            )
                            if parts == ("nix", "var", "nix", "db", "db.sqlite"):
                                extracted = archive.extractfile(member)
                                assert extracted is not None
                                sqlite_dest.write_bytes(extracted.read())
                                found_sqlite = True
                            elif is_top and parts == ("etc", "nix", "nix.conf"):
                                extracted = archive.extractfile(member)
                                assert extracted is not None
                                nix_conf = extracted.read().decode("utf-8")
                            elif is_top and parts in settings_targets:
                                extracted = archive.extractfile(member)
                                assert extracted is not None
                                top_machine_settings[settings_targets[parts]] = (
                                    extracted.read().decode("utf-8")
                                )

                while uncompressed_reader.read(65536):
                    pass
            while compressed_reader.read(65536):
                pass

        assert compressed_reader.bytes_read == expected_size, (
            f"Layer {idx} byte length mismatch: {compressed_reader.bytes_read} != {expected_size}"
        )
        assert compressed_reader.digest() == layer["digest"], (
            f"Layer {idx} compressed digest mismatch: {compressed_reader.digest()} != {layer['digest']}"
        )
        assert uncompressed_reader.digest() == diff_ids[idx], (
            f"Layer {idx} diff_id mismatch: {uncompressed_reader.digest()} != {diff_ids[idx]}"
        )

        if not is_top:
            duplicates = seen_store_roots & layer_store_roots
            assert not duplicates, (
                f"Duplicate /nix/store paths in layer {idx}: {sorted(duplicates)[:10]}"
            )
            seen_store_roots |= layer_store_roots

    assert found_sqlite, "Missing /nix/var/nix/db/db.sqlite in merged OCI image"
    assert nix_conf is not None, "Missing /etc/nix/nix.conf in top layer"
    settings = {}
    for line in nix_conf.splitlines():
        key, separator, value = line.partition("#")[0].partition("=")
        if separator:
            settings[key.strip()] = value.strip()
    assert settings.get("sandbox") == "false", settings
    assert settings.get("require-sigs") == "true", settings
    return vfs, seen_store_roots, top_machine_settings


def nix32(digest: bytes | bytearray) -> str:
    alphabet = "0123456789abcdfghijklmnpqrsvwxyz"
    value = int.from_bytes(digest, "little")
    return "".join(
        alphabet[(value >> shift) & 31]
        for shift in reversed(range(0, len(digest) * 8, 5))
    )


def verify_nix_db_and_gcroots(
    sqlite_path: Path,
    vfs: dict[tuple[str, ...], VfsNode],
    seen_store_roots: set[str],
) -> int:
    uri = f"file:{sqlite_path}?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as conn:
        valid_paths = {
            str(row[0]) for row in conn.execute("SELECT path FROM ValidPaths")
        }
        ca_source_paths = 0
        rows = conn.execute("""
            SELECT v.path, v.hash, v.ca FROM ValidPaths v
            WHERE NOT EXISTS (SELECT 1 FROM Refs r WHERE r.referrer = v.id)
        """)
        for path, nar_hash, ca in rows:
            name = Path(path).name.partition("-")[2]
            if not name or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", nar_hash):
                continue
            nar_digest = bytes.fromhex(nar_hash.removeprefix("sha256:"))
            fingerprint = f"source:sha256:{nar_digest.hex()}:/nix/store:{name}"
            digest = hashlib.sha256(fingerprint.encode()).digest()
            folded = bytearray(digest[:20])
            for i, byte in enumerate(digest[20:]):
                folded[i] ^= byte
            if path != f"/nix/store/{nix32(folded)}-{name}":
                continue

            expected_ca = f"fixed:r:sha256:{nix32(nar_digest)}"
            assert ca == expected_ca, (
                f"{path}: expected ValidPaths.ca {expected_ca!r}, got {ca!r}"
            )
            ca_source_paths += 1
        assert ca_source_paths > 0, "Expected a content-addressed source in ValidPaths"

    gcroot_prefix = ("nix", "var", "nix", "gcroots", "docker")
    gcroot_targets: set[str] = set()
    for key, node in vfs.items():
        if (
            len(key) == len(gcroot_prefix) + 1
            and key[: len(gcroot_prefix)] == gcroot_prefix
        ):
            assert node.kind == "symlink", (
                f"Expected symlink GC root at {key}, got {node}"
            )
            gcroot_targets.add(node.linkname)

    missing_in_db = seen_store_roots - valid_paths
    extra_in_db = valid_paths - seen_store_roots
    assert not missing_in_db and not extra_in_db, (
        f"ValidPaths mismatch against store layers: missing_in_db={sorted(missing_in_db)[:10]}, "
        f"extra_in_db={sorted(extra_in_db)[:10]}"
    )

    missing_gcroots = seen_store_roots - gcroot_targets
    extra_gcroots = gcroot_targets - seen_store_roots
    assert not missing_gcroots and not extra_gcroots, (
        f"gcroots/docker mismatch against store layers: missing={sorted(missing_gcroots)[:10]}, "
        f"extra={sorted(extra_gcroots)[:10]}"
    )
    return ca_source_paths


def is_traversable_by_vscode(node: VfsNode) -> bool:
    if node.kind != "dir":
        return False
    if node.uid == 1000:
        return (node.mode & 0o100) != 0
    if node.gid == 1000:
        return (node.mode & 0o010) != 0
    return (node.mode & 0o001) != 0


def check_layout(
    oci_dir: Path,
    cache_layout_path: Path,
    *,
    filesystem_root: Path | None = None,
    server_roots: tuple[str, ...] = DEFAULT_SERVER_ROOTS,
    closure_store_paths: Path | None = None,
    copy_to_roots: tuple[str, ...] = (),
    expected_revision: str | None = None,
    expected_dirty: str | None = None,
) -> dict:
    expected_cache_layout = json.loads(cache_layout_path.read_text(encoding="utf-8"))
    mounts = expected_cache_layout.get("mounts") or []
    assert isinstance(mounts, list) and len(mounts) > 0, expected_cache_layout

    oci_layout_file = oci_dir / "oci-layout"
    assert oci_layout_file.is_file(), f"Missing {oci_layout_file}"
    layout_meta = json.loads(oci_layout_file.read_text(encoding="utf-8"))
    assert layout_meta.get("imageLayoutVersion") == "1.0.0", layout_meta

    index_path = oci_dir / "index.json"
    assert index_path.is_file(), f"Missing {index_path}"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    manifests = index.get("manifests")
    assert isinstance(manifests, list) and len(manifests) == 1, (
        f"Expected exactly 1 manifest in index.json, got {manifests}"
    )

    desc = manifests[0]
    annotations = desc.get("annotations") or {}
    ref = annotations.get("org.opencontainers.image.ref.name")
    assert ref == "latest", f"Unexpected manifest ref annotation: {desc}"

    manifest = read_verified_json(oci_dir, desc)
    layers = manifest["layers"]
    assert MIN_LAYER_COUNT <= len(layers) <= MAX_LAYER_COUNT, (
        f"Expected {MIN_LAYER_COUNT}..{MAX_LAYER_COUNT} layers, got {len(layers)}"
    )

    cfg_doc = read_verified_json(oci_dir, manifest["config"])
    diff_ids = (cfg_doc.get("rootfs") or {}).get("diff_ids") or []
    assert len(diff_ids) == len(layers), (len(diff_ids), len(layers))

    cfg = cfg_doc["config"]
    assert cfg.get("User") == "vscode", cfg.get("User")
    assert cfg.get("WorkingDir") == "/workspaces", cfg.get("WorkingDir")
    assert cfg.get("Entrypoint") == ["/usr/bin/devcontainer-entrypoint"], cfg.get(
        "Entrypoint"
    )
    assert cfg.get("Cmd") == ["/bin/bash"], cfg.get("Cmd")

    labels = cfg.get("Labels") or {}
    for required_label in (
        "org.opencontainers.image.revision",
        "org.opencontainers.image.version",
        "devcontainers.nix.dirty",
        "devcontainers.nix.cache-layout",
        "devcontainer.metadata",
    ):
        assert required_label in labels and labels[required_label] != "", required_label

    if expected_revision is not None:
        assert labels["org.opencontainers.image.revision"] == expected_revision, (
            f"Expected org.opencontainers.image.revision={expected_revision!r}, "
            f"got {labels['org.opencontainers.image.revision']!r}"
        )
    if expected_dirty is not None:
        assert labels["devcontainers.nix.dirty"] == expected_dirty, (
            f"Expected devcontainers.nix.dirty={expected_dirty!r}, "
            f"got {labels['devcontainers.nix.dirty']!r}"
        )
        if expected_dirty == "false":
            assert re.fullmatch(
                r"[0-9a-f]{40}", labels["org.opencontainers.image.revision"]
            ), (
                f"Clean checkout OCI revision must be a 40-char lowercase hex SHA, "
                f"got {labels['org.opencontainers.image.revision']!r}"
            )

    label_cache_layout = json.loads(labels["devcontainers.nix.cache-layout"])
    assert label_cache_layout == expected_cache_layout, (
        "OCI label devcontainers.nix.cache-layout differs from data/cache-layout.json"
    )

    meta_list = json.loads(labels["devcontainer.metadata"])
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
    assert any(
        "readonly" in m and ".devcontainer" in m for m in meta.get("mounts", [])
    ), meta

    env = parse_env_list(cfg.get("Env") or [])
    assert env.get("PATH") == EXPECTED_PATH, env.get("PATH")

    for item in mounts:
        env_key = item.get("env")
        if env_key is not None:
            assert env.get(env_key) == item["target"], (
                f"Cache layout env {env_key} mismatch: {env.get(env_key)!r} != {item['target']!r}"
            )

    for key in ISOLATED_PROJECT_ENV_KEYS:
        assert key not in env, f"Unexpected cross-project cache variable in Env: {key}"

    assert len(server_roots) == 3, f"Expected 3 serverRoots, got {server_roots}"

    with tempfile.TemporaryDirectory(prefix="check-oci-sqlite-") as tmp_dir:
        sqlite_path = Path(tmp_dir) / "db.sqlite"
        vfs, seen_store_roots, top_machine_settings = stream_and_merge_layers(
            oci_dir,
            layers,
            diff_ids,
            sqlite_path,
            server_roots=server_roots,
        )
        ca_source_paths = verify_nix_db_and_gcroots(sqlite_path, vfs, seen_store_roots)

    closure_verified = 0
    if closure_store_paths is not None:
        raw_closure = {
            line.strip()
            for line in closure_store_paths.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        assert raw_closure, f"Empty closure store-paths file: {closure_store_paths}"
        for store_path in raw_closure:
            assert re.fullmatch(r"/nix/store/[0-9a-z]{32}-[^/]+", store_path), (
                f"Malformed store path in {closure_store_paths}: {store_path!r}"
            )
        unpacked_roots = set(copy_to_roots)
        assert unpacked_roots <= raw_closure, (
            f"copyToRoot paths missing from closureInfo: {sorted(unpacked_roots - raw_closure)}"
        )
        expected_shipped_closure = raw_closure - unpacked_roots
        assert expected_shipped_closure, "Expected non-empty runtime /nix/store closure"
        missing_from_layers = expected_shipped_closure - seen_store_roots
        assert not missing_from_layers, (
            f"Runtime closure /nix/store paths missing from OCI store layers: "
            f"{sorted(missing_from_layers)[:10]}"
        )
        for store_path in expected_shipped_closure:
            assert ("nix", "store", Path(store_path).name) in vfs, (
                f"Runtime closure /nix/store path missing in merged VFS: {store_path}"
            )
        closure_verified = len(expected_shipped_closure)

    expected_settings_paths = {
        f"{root}/data/Machine/settings.json" for root in server_roots
    }
    missing_top_settings = sorted(expected_settings_paths - set(top_machine_settings))
    assert not missing_top_settings, (
        f"Missing Machine/settings.json in OCI top layer: {missing_top_settings}"
    )
    for settings_path in sorted(expected_settings_paths):
        resolved_settings = resolve_vfs(vfs, settings_path, follow_final=False)
        assert resolved_settings is not None and resolved_settings[1].kind == "file", (
            f"Missing regular file {settings_path} in merged VFS: {resolved_settings}"
        )
        assert resolved_settings[1].mode == 0o444, (
            f"Expected mode 0444 on {settings_path}, got {oct(resolved_settings[1].mode)}"
        )
        assert (resolved_settings[1].uid, resolved_settings[1].gid) == (0, 0), (
            f"Expected root:root (0:0) ownership on {settings_path}, "
            f"got {(resolved_settings[1].uid, resolved_settings[1].gid)}"
        )
        tar_text = top_machine_settings[settings_path]
        settings_doc = json.loads(tar_text)
        assert isinstance(settings_doc, dict), (
            f"Expected JSON object in {settings_path}"
        )
        for key, expected_bin in (
            ("rust-analyzer.server.path", "/usr/bin/rust-analyzer"),
            ("nix.serverPath", "/usr/bin/nixd"),
        ):
            assert settings_doc.get(key) == expected_bin, (
                f"{settings_path}: expected {key}={expected_bin!r}, got {settings_doc.get(key)!r}"
            )
        if filesystem_root is not None:
            fs_settings = filesystem_root / settings_path.lstrip("/")
            assert fs_settings.is_file() and not fs_settings.is_symlink(), (
                f"Missing Machine/settings.json in filesystemRoot: {fs_settings}"
            )
            fs_mode = fs_settings.stat().st_mode & 0o7777
            assert fs_mode == 0o444, (
                f"Expected mode 0444 on {fs_settings}, got {oct(fs_mode)}"
            )
            assert tar_text == fs_settings.read_text(encoding="utf-8"), (
                f"OCI top layer {settings_path} differs from filesystemRoot"
            )

    assert resolve_vfs(vfs, "/usr/sbin/ldconfig", follow_final=False) is None
    assert resolve_vfs(vfs, "/sbin/ldconfig", follow_final=False) is None

    for rel_dir in ("nixpkgs", "rust-overlay"):
        resolved_dir = resolve_vfs(
            vfs, f"/usr/share/devcontainer/{rel_dir}", follow_final=True
        )
        assert resolved_dir is not None and resolved_dir[1].kind == "dir", (
            rel_dir,
            resolved_dir,
        )
    for rel_file in ("nixpkgs-cache-key", "extensions.json"):
        resolved_file = resolve_vfs(
            vfs, f"/usr/share/devcontainer/{rel_file}", follow_final=True
        )
        assert resolved_file is not None and resolved_file[1].kind == "file", (
            rel_file,
            resolved_file,
        )

    usr_bin_resolved = resolve_vfs(vfs, "/usr/bin", follow_final=True)
    assert usr_bin_resolved is not None and usr_bin_resolved[1].kind == "dir"
    usr_bin_prefix = usr_bin_resolved[0]
    all_usr_bin_entries = {
        key[-1]
        for key in vfs
        if len(key) == len(usr_bin_prefix) + 1
        and key[: len(usr_bin_prefix)] == usr_bin_prefix
    }
    for entry in sorted(all_usr_bin_entries):
        target = resolve_vfs(vfs, f"/usr/bin/{entry}", follow_final=True)
        assert target is not None and target[1].kind == "file", (
            f"/usr/bin/{entry} did not resolve to a regular file: {target}"
        )
        for depth in range(1, len(target[0])):
            anc_parts = target[0][:depth]
            anc_node = vfs.get(anc_parts)
            assert anc_node is not None and is_traversable_by_vscode(anc_node), (
                f"Ancestor /{'/'.join(anc_parts)} of /usr/bin/{entry} is not traversable by vscode (1000:1000): {anc_node}"
            )

    cmds = {entry for entry in all_usr_bin_entries if not entry.startswith(".")}
    missing_cmds = REQUIRED_COMMANDS - cmds
    assert not missing_cmds, f"Missing commands in /usr/bin: {sorted(missing_cmds)}"

    for cmd in sorted(cmds):
        target = resolve_vfs(vfs, f"/usr/bin/{cmd}", follow_final=True)
        assert (
            target is not None
            and target[1].kind == "file"
            and (target[1].mode & 0o111) == 0o111
        ), (
            f"/usr/bin/{cmd} is not executable by vscode (1000:1000, mode & 0o111 == 0o111): {target}"
        )

    def check_dir_meta(path_str: str) -> tuple[int, int, int] | None:
        res = resolve_vfs(vfs, path_str, follow_final=False)
        if res is None or res[1].kind != "dir" or not res[1].explicit:
            return None
        return (res[1].uid, res[1].gid, res[1].mode)

    assert check_dir_meta("/workspaces") == (0, 0, 0o1777), check_dir_meta(
        "/workspaces"
    )
    assert check_dir_meta("/var") == (0, 0, 0o755), check_dir_meta("/var")
    assert check_dir_meta("/var/cache") == (0, 0, 0o755), check_dir_meta("/var/cache")

    expected_user_dirs: set[tuple[str, ...]] = {
        ("home", "vscode", ".android"),
        ("home", "vscode", ".codex"),
        ("home", "vscode", ".gemini"),
        ("home", "vscode", ".config", "opencode"),
        ("home", "vscode", ".local", "share", "opencode"),
        ("home", "vscode", ".local", "state", "opencode"),
    }
    for item in mounts:
        expected_mode = int(item["mode"], 8)
        actual_meta = check_dir_meta(item["target"])
        assert actual_meta == (1000, 1000, expected_mode), (
            f"Expected {item['target']} owned by 1000:1000 mode {oct(expected_mode)}, got {actual_meta}"
        )
        expected_user_dirs |= home_ancestors(item["target"])

    for dir_parts in sorted(expected_user_dirs):
        node = vfs.get(dir_parts)
        assert (
            node is not None
            and node.kind == "dir"
            and node.explicit
            and (node.uid, node.gid) == (1000, 1000)
        ), (
            f"Expected /{'/'.join(dir_parts)} pre-created as 1000:1000 directory, got {node}"
        )

    summary = {
        "latestDigest": desc["digest"],
        "layers": len(layers),
        "storePaths": len(seen_store_roots),
        "closurePathsVerified": closure_verified,
        "caSourcePaths": ca_source_paths,
        "cachePools": len(mounts),
        "usrBinCount": len(cmds),
    }
    print("OCI_LAYOUT_OK", json.dumps(summary, sort_keys=True))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("oci_dir", type=Path, help="Path to OCI layout directory")
    parser.add_argument(
        "--cache-layout",
        type=Path,
        default=REPO_ROOT / "data" / "cache-layout.json",
        help="Path to data/cache-layout.json",
    )
    parser.add_argument(
        "--filesystem-root",
        type=Path,
        default=None,
        help="Optional filesystemRoot derivation path for Machine/settings.json parity",
    )
    parser.add_argument(
        "--server-roots-json",
        default=None,
        help="Optional JSON list of VS Code server roots",
    )
    parser.add_argument(
        "--closure-store-paths",
        type=Path,
        default=None,
        help="Optional closureInfo/store-paths file to verify 100% shipment in OCI layers",
    )
    parser.add_argument(
        "--copy-to-root",
        dest="copy_to_roots",
        action="append",
        default=[],
        help="Store path unpacked via copyToRoot rather than stored under /nix/store (repeatable)",
    )
    parser.add_argument(
        "--expected-revision",
        default=None,
        help="Expected org.opencontainers.image.revision label value",
    )
    parser.add_argument(
        "--expected-dirty",
        choices=("true", "false"),
        default=None,
        help="Expected devcontainers.nix.dirty label value",
    )
    args = parser.parse_args(argv)
    server_roots = (
        tuple(json.loads(args.server_roots_json))
        if args.server_roots_json is not None
        else DEFAULT_SERVER_ROOTS
    )
    check_layout(
        args.oci_dir,
        args.cache_layout,
        filesystem_root=args.filesystem_root,
        server_roots=server_roots,
        closure_store_paths=args.closure_store_paths,
        copy_to_roots=tuple(args.copy_to_roots),
        expected_revision=args.expected_revision,
        expected_dirty=args.expected_dirty,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
