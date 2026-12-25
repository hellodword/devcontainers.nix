"""Symlink-safe online and idle garbage collection driven by data/cache-layout.json."""

from __future__ import annotations

import argparse
import json
import math
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import devcontainer_state as state

DEFAULT_GRACE_SECONDS = 600.0
MOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MODE_RE = re.compile(r"^0[0-7]{3}$")
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
ALLOWED_TARGET_PREFIXES = ("/home/vscode/", "/var/cache/")
SUPPORTED_STRATEGIES = {
    "nix-tombstone",
    "cargo",
    "uv",
    "npm",
    "gradle",
    "idle-age-and-quota",
    "idle-quota-reset",
    "manual",
}
GRADLE_RECLAIMABLE_SUBDIRS = (
    "caches",
    "daemon",
    "wrapper/dists",
    "native",
    ".tmp",
)


@dataclass(frozen=True)
class NarInfoEntry:
    path: Path
    store_hash: str
    nar_name: str
    mtime: float
    info_size: int


def default_cache_layout_path() -> Path:
    return Path(__file__).resolve().parent / "cache-layout.json"


def load_cache_layout(layout_path: Path | None = None) -> list[dict]:
    path = layout_path or default_cache_layout_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Invalid cache layout object in {path}")
    if "version" in data and (type(data["version"]) is not int or data["version"] != 1):
        raise ValueError(f"Unsupported cache layout version in {path}")
    mounts = data.get("mounts")
    if not isinstance(mounts, list) or not mounts:
        raise ValueError(f"Empty or invalid mounts in {path}")

    seen_ids: set[str] = set()
    seen_targets: set[str] = set()
    validated: list[dict] = []
    for item in mounts:
        if not isinstance(item, dict):
            raise TypeError(f"Invalid mount entry in {path}: {item!r}")
        mount_id = item.get("id")
        target = item.get("target")
        mode = item.get("mode")
        env_name = item.get("env")
        prune_spec = item.get("prune")
        if not isinstance(mount_id, str) or not MOUNT_ID_RE.match(mount_id):
            raise ValueError(f"Invalid mount id in {path}: {mount_id!r}")
        if mount_id in seen_ids:
            raise ValueError(f"Duplicate mount id in {path}: {mount_id!r}")
        seen_ids.add(mount_id)
        if (
            not isinstance(target, str)
            or "\x00" in target
            or not target.startswith(ALLOWED_TARGET_PREFIXES)
            or posixpath.normpath(target) != target
            or ".." in Path(target).parts
        ):
            raise ValueError(f"Invalid target path for {mount_id}: {target!r}")
        if target in seen_targets:
            raise ValueError(f"Duplicate target path in {path}: {target!r}")
        seen_targets.add(target)
        if not isinstance(mode, str) or not MODE_RE.fullmatch(mode):
            raise ValueError(f"Invalid mode for {mount_id}: {mode!r}")
        if env_name is not None and (
            not isinstance(env_name, str) or not ENV_NAME_RE.fullmatch(env_name)
        ):
            raise ValueError(f"Invalid env name for {mount_id}: {env_name!r}")
        if not isinstance(prune_spec, dict):
            raise TypeError(f"Missing prune policy for {mount_id}")
        strategy = prune_spec.get("strategy")
        if strategy not in SUPPORTED_STRATEGIES:
            raise ValueError(f"Unsupported prune strategy for {mount_id}: {strategy!r}")
        raw_max_bytes = prune_spec.get("maxBytes")
        if raw_max_bytes is not None and (
            isinstance(raw_max_bytes, bool)
            or not isinstance(raw_max_bytes, int)
            or raw_max_bytes <= 0
        ):
            raise ValueError(
                f"Invalid prune.maxBytes for {mount_id}: {raw_max_bytes!r}"
            )
        raw_max_age = prune_spec.get("maxAgeDays")
        if raw_max_age is not None and (
            isinstance(raw_max_age, bool)
            or not isinstance(raw_max_age, (int, float))
            or not math.isfinite(raw_max_age)
            or raw_max_age <= 0
        ):
            raise ValueError(
                f"Invalid prune.maxAgeDays for {mount_id}: {raw_max_age!r}"
            )
        validated.append(item)
    return validated


def _is_plain_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _path_absent(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _unlock_plain_dir_mode(path: Path) -> None:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except PermissionError:
        if not hasattr(os, "O_PATH"):
            return
        path_flags = os.O_PATH | os.O_CLOEXEC
        if hasattr(os, "O_DIRECTORY"):
            path_flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            path_flags |= os.O_NOFOLLOW
        try:
            pfd = os.open(path, path_flags)
        except OSError:
            return
        try:
            st = os.fstat(pfd)
            if stat.S_ISDIR(st.st_mode) and (stat.S_IMODE(st.st_mode) & 0o700) != 0o700:
                new_mode = stat.S_IMODE(st.st_mode) | 0o700
                try:
                    os.chmod(f"/proc/self/fd/{pfd}", new_mode)
                except OSError:
                    try:
                        cur = os.lstat(path)
                        if stat.S_ISDIR(cur.st_mode) and (cur.st_dev, cur.st_ino) == (
                            st.st_dev,
                            st.st_ino,
                        ):
                            os.chmod(path, new_mode)
                    except OSError:
                        pass
        except OSError:
            pass
        finally:
            os.close(pfd)
        return
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (stat.S_IMODE(st.st_mode) & 0o700) != 0o700:
            os.fchmod(fd, stat.S_IMODE(st.st_mode) | 0o700)
    except OSError:
        pass
    finally:
        os.close(fd)


def _scandir_dir(path: Path, *, dry_run: bool) -> list[os.DirEntry]:
    try:
        return list(os.scandir(path))
    except PermissionError:
        if dry_run:
            raise
        _unlock_plain_dir_mode(path)
        return list(os.scandir(path))


def tree_bytes(root: Path, *, dry_run: bool = False) -> int:
    if not _is_plain_dir(root):
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = _scandir_dir(current, dry_run=dry_run)
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(Path(entry.path))
            elif stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def _safe_remove_entry(target: Path, *, dry_run: bool) -> tuple[int, bool]:
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return 0, True
    except OSError:
        return 0, False

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        size = st.st_size if stat.S_ISREG(st.st_mode) else 0
        if dry_run:
            return size, True
        try:
            os.unlink(target)
        except FileNotFoundError:
            return 0, True
        except PermissionError:
            _unlock_plain_dir_mode(target.parent)
            try:
                os.unlink(target)
            except FileNotFoundError:
                return 0, True
            except OSError:
                return 0, False
        except OSError:
            return 0, False
        return size, True

    reclaimed = 0
    ok = True
    if not dry_run:
        _unlock_plain_dir_mode(target)
    try:
        children = _scandir_dir(target, dry_run=dry_run)
    except FileNotFoundError:
        return 0, True
    except OSError:
        return 0, False
    for child in children:
        child_reclaimed, child_ok = _safe_remove_entry(
            Path(child.path), dry_run=dry_run
        )
        reclaimed += child_reclaimed
        if not child_ok:
            ok = False
    if not dry_run:
        try:
            os.rmdir(target)
        except FileNotFoundError:
            pass
        except PermissionError:
            _unlock_plain_dir_mode(target.parent)
            try:
                os.rmdir(target)
            except FileNotFoundError:
                pass
            except OSError:
                ok = False
        except OSError:
            ok = False
    return reclaimed, ok


def safe_remove_entry(target: Path, *, dry_run: bool) -> int:
    reclaimed, _ = _safe_remove_entry(target, dry_run=dry_run)
    return reclaimed


def _safe_clear_dir_contents(directory: Path, *, dry_run: bool) -> tuple[int, bool]:
    if not _is_plain_dir(directory):
        return 0, False
    if not dry_run:
        _unlock_plain_dir_mode(directory)
    try:
        children = _scandir_dir(directory, dry_run=dry_run)
    except OSError:
        return 0, False
    reclaimed = 0
    ok = True
    for child in children:
        child_reclaimed, child_ok = _safe_remove_entry(
            Path(child.path), dry_run=dry_run
        )
        reclaimed += child_reclaimed
        if not child_ok:
            ok = False
    if not dry_run and ok:
        try:
            with os.scandir(directory) as remaining:
                if any(True for _ in remaining):
                    ok = False
        except OSError:
            ok = False
    return reclaimed, ok


def safe_clear_dir_contents(directory: Path, *, dry_run: bool) -> int:
    reclaimed, _ = _safe_clear_dir_contents(directory, dry_run=dry_run)
    return reclaimed


def _parse_narinfo_file(path: Path, st: os.stat_result) -> NarInfoEntry | None:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(65536)
    except OSError:
        return None
    nar_name = ""
    for raw_line in text.splitlines():
        if raw_line.startswith("URL:"):
            url = raw_line.split(":", 1)[1].strip()
            if url.startswith("nar/") and "/" not in url.removeprefix("nar/"):
                nar_name = url.removeprefix("nar/")
            break
    if not nar_name:
        return None
    return NarInfoEntry(
        path=path,
        store_hash=path.name.removesuffix(".narinfo"),
        nar_name=nar_name,
        mtime=st.st_mtime,
        info_size=st.st_size,
    )


def prune_nix_cache(
    cache_dir: Path,
    *,
    max_age_days: float,
    max_bytes: int,
    grace_seconds: float,
    idle: bool,
    dry_run: bool,
    now: float,
) -> dict:
    if not _is_plain_dir(cache_dir):
        return {"present": False, "strategy": "nix-tombstone", "reclaimedBytes": 0}

    staging_dir = cache_dir / ".staging"
    nar_dir = cache_dir / "nar"
    if not dry_run and os.access(cache_dir, os.W_OK | os.X_OK):
        try:
            staging_dir.mkdir(mode=0o755, exist_ok=True)
        except OSError:
            pass

    stale_tmp_count, stale_tmp_bytes = state.sweep_stale_staging(
        staging_dir,
        max_age_seconds=max(grace_seconds, state.STAGING_MAX_AGE_SECONDS),
        now=now,
        dry_run=dry_run,
    )

    nar_files: dict[str, tuple[Path, int, float]] = {}
    if _is_plain_dir(nar_dir):
        try:
            for entry in os.scandir(nar_dir):
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    if not dry_run:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    continue
                if stat.S_ISREG(st.st_mode):
                    nar_files[entry.name] = (
                        Path(entry.path),
                        st.st_size,
                        max(st.st_ctime, st.st_mtime),
                    )
        except OSError:
            pass

    nar_sweep_safe = True
    narinfos: list[NarInfoEntry] = []
    try:
        cache_entries = list(os.scandir(cache_dir))
    except OSError:
        cache_entries = []
        nar_sweep_safe = False

    for entry in cache_entries:
        if not entry.name.endswith(".narinfo"):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            nar_sweep_safe = False
            continue
        if stat.S_ISLNK(st.st_mode):
            if not dry_run:
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        entry_path = Path(entry.path)
        parsed = _parse_narinfo_file(entry_path, st)
        if parsed is not None:
            narinfos.append(parsed)
        elif not _path_absent(entry_path):
            nar_sweep_safe = False

    evicted: list[NarInfoEntry] = []
    surviving: list[NarInfoEntry] = []
    age_cutoff = max_age_days * 86400.0
    for rec in narinfos:
        if max_age_days > 0 and (now - rec.mtime) > age_cutoff:
            evicted.append(rec)
        else:
            surviving.append(rec)

    if max_bytes > 0 and surviving:
        low_watermark = int(max_bytes * 0.8)
        nar_refcounts: dict[str, int] = {}
        referenced_bytes = 0
        for item in surviving:
            referenced_bytes += item.info_size
            prev_count = nar_refcounts.get(item.nar_name, 0)
            nar_refcounts[item.nar_name] = prev_count + 1
            if prev_count == 0 and item.nar_name in nar_files:
                referenced_bytes += nar_files[item.nar_name][1]

        if referenced_bytes > max_bytes:
            surviving.sort(key=lambda item: (item.mtime, item.store_hash))
            keep_from = 0
            total_surviving = len(surviving)
            while keep_from < total_surviving and referenced_bytes > low_watermark:
                rec = surviving[keep_from]
                keep_from += 1
                evicted.append(rec)
                referenced_bytes -= rec.info_size
                remaining_refs = nar_refcounts[rec.nar_name] - 1
                nar_refcounts[rec.nar_name] = remaining_refs
                if remaining_refs == 0 and rec.nar_name in nar_files:
                    referenced_bytes -= nar_files[rec.nar_name][1]
            surviving = surviving[keep_from:]

    reclaimed_bytes = stale_tmp_bytes
    tombstoned_count = 0
    unlinked_info_count = 0
    protected_nars: set[str] = set()
    evicted_succeeded: list[NarInfoEntry] = []
    failed_evictions: list[NarInfoEntry] = []

    for rec in evicted:
        if dry_run:
            if idle:
                unlinked_info_count += 1
                reclaimed_bytes += rec.info_size
            else:
                tombstoned_count += 1
            evicted_succeeded.append(rec)
            continue

        if idle:
            try:
                rec.path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                failed_evictions.append(rec)
                continue
            unlinked_info_count += 1
            reclaimed_bytes += rec.info_size
            evicted_succeeded.append(rec)
        else:
            if not _is_plain_dir(staging_dir):
                failed_evictions.append(rec)
                continue
            tombstone = staging_dir / f"gc-{rec.store_hash}.narinfo"
            try:
                os.replace(rec.path, tombstone)
            except FileNotFoundError:
                if not _path_absent(rec.path):
                    failed_evictions.append(rec)
                continue
            except OSError:
                failed_evictions.append(rec)
                continue
            tombstoned_count += 1
            evicted_succeeded.append(rec)
            try:
                os.utime(tombstone, (now, now))
            except OSError:
                protected_nars.add(rec.nar_name)

    surviving.extend(failed_evictions)
    protected_nars.update(rec.nar_name for rec in surviving)

    expired_tombstones = 0
    staging_entries: list[os.DirEntry] | None = None
    try:
        staging_st = os.lstat(staging_dir)
    except FileNotFoundError:
        staging_entries = []
    except OSError:
        nar_sweep_safe = False
    else:
        if stat.S_ISDIR(staging_st.st_mode):
            try:
                staging_entries = list(os.scandir(staging_dir))
            except OSError:
                nar_sweep_safe = False
        else:
            staging_entries = []

    for entry in staging_entries or ():
        if not (entry.name.startswith("gc-") and entry.name.endswith(".narinfo")):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            if not idle:
                nar_sweep_safe = False
            continue
        if stat.S_ISLNK(st.st_mode):
            if not dry_run:
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        entry_path = Path(entry.path)
        if not idle and (now - st.st_mtime) < grace_seconds:
            parsed = _parse_narinfo_file(entry_path, st)
            if parsed is not None:
                protected_nars.add(parsed.nar_name)
            elif not _path_absent(entry_path):
                nar_sweep_safe = False
        else:
            if dry_run:
                expired_tombstones += 1
                reclaimed_bytes += st.st_size
            else:
                try:
                    os.unlink(entry.path)
                except FileNotFoundError:
                    pass
                except OSError:
                    parsed = _parse_narinfo_file(entry_path, st)
                    if parsed is not None:
                        protected_nars.add(parsed.nar_name)
                    elif not _path_absent(entry_path):
                        nar_sweep_safe = False
                else:
                    expired_tombstones += 1
                    reclaimed_bytes += st.st_size

    if not idle and dry_run:
        for rec in evicted_succeeded:
            protected_nars.add(rec.nar_name)

    removed_nars = 0
    if nar_sweep_safe:
        for nar_name, (nar_path, nar_size, nar_ts) in nar_files.items():
            if nar_name in protected_nars:
                continue
            if not idle and (now - nar_ts) < grace_seconds:
                continue
            if not dry_run:
                if not idle:
                    try:
                        fresh_st = os.lstat(nar_path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(fresh_st.st_mode):
                        continue
                    if (
                        now - max(fresh_st.st_ctime, fresh_st.st_mtime)
                    ) < grace_seconds:
                        continue
                try:
                    nar_path.unlink()
                except OSError:
                    continue
            removed_nars += 1
            reclaimed_bytes += nar_size

    return {
        "present": True,
        "strategy": "nix-tombstone",
        "evictedNarinfos": len(evicted_succeeded),
        "tombstonedNarinfos": tombstoned_count,
        "removedNarinfos": unlinked_info_count + expired_tombstones,
        "removedNars": removed_nars,
        "removedStaleTemps": stale_tmp_count,
        "survivingNarinfos": len(surviving),
        "reclaimedBytes": reclaimed_bytes,
    }


_AUTO_UV_BIN = object()


def _find_uv_binary() -> str | None:
    on_path = shutil.which("uv")
    if on_path:
        return on_path
    candidates = sorted(Path("/nix/store").glob("*-uv-*/bin/uv"))
    for candidate in reversed(candidates):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def prune_uv_cache(
    uv_dir: Path,
    *,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
    uv_bin: str | None | object = _AUTO_UV_BIN,
) -> dict:
    if not _is_plain_dir(uv_dir):
        return {"present": False, "strategy": "uv", "reclaimedBytes": 0}
    before = tree_bytes(uv_dir, dry_run=dry_run)
    ran_uv_prune = False
    resolved_uv = _find_uv_binary() if uv_bin is _AUTO_UV_BIN else uv_bin
    if isinstance(resolved_uv, str) and resolved_uv and not dry_run:
        clean_env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "UV_NO_CONFIG": "1"}
        res = subprocess.run(
            [
                resolved_uv,
                "cache",
                "prune",
                "--ci",
                "--no-config",
                "--offline",
                "--quiet",
                "--cache-dir",
                str(uv_dir),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_env,
            check=False,
        )
        ran_uv_prune = res.returncode == 0

    after = tree_bytes(uv_dir, dry_run=dry_run)
    reclaimed = max(0, before - after)
    reset = False
    if idle and max_bytes > 0 and after > max_bytes:
        reset_reclaimed, reset_ok = _safe_clear_dir_contents(uv_dir, dry_run=dry_run)
        reclaimed += reset_reclaimed
        reset = True if dry_run else reset_ok
    return {
        "present": True,
        "strategy": "uv",
        "uvPruneExecuted": ran_uv_prune,
        "quotaReset": reset,
        "reclaimedBytes": reclaimed,
    }


def _is_valid_internal_symlink(
    link_path: Path, root_real: Path, pool_root: Path | None = None
) -> bool:
    """Return True iff link_path resolves strictly within root_real to an existing target."""
    try:
        rel_link = link_path.relative_to(root_real)
    except ValueError:
        return False

    root_prefixes = [root_real.parts]
    if pool_root is not None and pool_root.parts != root_real.parts:
        root_prefixes.append(pool_root.parts)

    def _strip_root_prefix(abs_target: str) -> list[str] | None:
        parts = Path(abs_target).parts
        for prefix in root_prefixes:
            if len(parts) >= len(prefix) and parts[: len(prefix)] == prefix:
                return list(parts[len(prefix) :])
        return None

    try:
        first_raw = os.readlink(link_path)
    except OSError:
        return False
    if not first_raw:
        return False

    must_be_dir = first_raw.endswith("/")
    if os.path.isabs(first_raw):
        initial = _strip_root_prefix(first_raw)
        if initial is None:
            return False
        cur: list[str] = []
        queue = deque(p for p in initial if p and p != ".")
    else:
        cur = list(rel_link.parent.parts)
        queue = deque(p for p in first_raw.split("/") if p and p != ".")

    hops = 0
    while queue:
        seg = queue.popleft()
        if seg == ".":
            continue
        if seg == "..":
            if not cur:
                return False
            cur.pop()
            continue
        cand = root_real.joinpath(*cur, seg)
        try:
            st = os.lstat(cand)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > 40:
                return False
            try:
                target_raw = os.readlink(cand)
            except OSError:
                return False
            if not target_raw:
                return False
            if not queue and target_raw.endswith("/"):
                must_be_dir = True
            if os.path.isabs(target_raw):
                stripped = _strip_root_prefix(target_raw)
                if stripped is None:
                    return False
                cur = []
                for part in reversed([p for p in stripped if p and p != "."]):
                    queue.appendleft(part)
            else:
                for part in reversed(
                    [p for p in target_raw.split("/") if p and p != "."]
                ):
                    queue.appendleft(part)
        else:
            if queue and not stat.S_ISDIR(st.st_mode):
                return False
            cur.append(seg)

    final_path = root_real.joinpath(*cur) if cur else root_real
    try:
        final_st = os.lstat(final_path)
    except OSError:
        return False
    return not must_be_dir or stat.S_ISDIR(final_st.st_mode)


def prune_expired_files(
    directory: Path, *, max_age_days: float, dry_run: bool, now: float
) -> int:
    if not _is_plain_dir(directory) or max_age_days <= 0:
        return 0
    try:
        root_real = directory.resolve(strict=True)
    except OSError:
        return 0
    cutoff = max_age_days * 86400.0
    reclaimed = 0
    symlinks: list[Path] = []
    subdirs_postorder: list[Path] = []

    def _walk(current: Path) -> None:
        nonlocal reclaimed
        try:
            entries = _scandir_dir(current, dry_run=dry_run)
        except OSError:
            return
        for entry in entries:
            child = Path(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                symlinks.append(child)
                continue
            if stat.S_ISDIR(st.st_mode):
                _walk(child)
                subdirs_postorder.append(child)
            elif stat.S_ISREG(st.st_mode):
                effective_ts = max(st.st_mtime, st.st_ctime)
                if (now - effective_ts) > cutoff:
                    reclaimed += safe_remove_entry(child, dry_run=dry_run)

    _walk(root_real)

    if not dry_run:
        remaining_symlinks = symlinks
        remaining_subdirs = subdirs_postorder
        while remaining_symlinks or remaining_subdirs:
            next_symlinks: list[Path] = []
            removed_any = False
            for link_path in remaining_symlinks:
                if _is_valid_internal_symlink(link_path, root_real, directory):
                    next_symlinks.append(link_path)
                else:
                    _, unlinked = _safe_remove_entry(link_path, dry_run=False)
                    if unlinked:
                        removed_any = True
            next_subdirs: list[Path] = []
            for subdir in remaining_subdirs:
                try:
                    os.rmdir(subdir)
                except FileNotFoundError:
                    removed_any = True
                except PermissionError:
                    _unlock_plain_dir_mode(subdir.parent)
                    try:
                        os.rmdir(subdir)
                    except FileNotFoundError:
                        removed_any = True
                    except OSError:
                        next_subdirs.append(subdir)
                    else:
                        removed_any = True
                except OSError:
                    next_subdirs.append(subdir)
                else:
                    removed_any = True
            if not removed_any:
                break
            remaining_symlinks = next_symlinks
            remaining_subdirs = next_subdirs
    return reclaimed


def _dir_reference_mtime(
    directory: Path, fallback_mtime: float, *, dry_run: bool = False
) -> float:
    marker = directory / ".cargo-ok"
    try:
        st = os.lstat(marker)
    except PermissionError:
        if dry_run:
            return fallback_mtime
        _unlock_plain_dir_mode(directory)
        try:
            st = os.lstat(marker)
        except OSError:
            return fallback_mtime
    except OSError:
        return fallback_mtime
    if stat.S_ISREG(st.st_mode):
        return st.st_mtime
    return fallback_mtime


def prune_cargo_cache(
    cargo_home: Path,
    *,
    max_age_days: float,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
    now: float,
) -> dict:
    if not _is_plain_dir(cargo_home):
        return {"present": False, "strategy": "cargo", "reclaimedBytes": 0}
    if not idle:
        return {
            "present": True,
            "strategy": "cargo",
            "skipped": "active_containers",
            "reclaimedBytes": 0,
        }

    reclaimed = 0
    removed_trees = 0
    removed_crates = 0
    removed_src_paths: set[Path] = set()
    cutoff = max_age_days * 86400.0

    for unpacked_parent in (
        cargo_home / "registry" / "src",
        cargo_home / "git" / "checkouts",
    ):
        if not _is_plain_dir(unpacked_parent):
            continue
        try:
            index_dirs = _scandir_dir(unpacked_parent, dry_run=dry_run)
        except OSError:
            continue
        for idx_entry in index_dirs:
            idx_path = Path(idx_entry.path)
            try:
                idx_st = idx_entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(idx_st.st_mode):
                safe_remove_entry(idx_path, dry_run=dry_run)
                continue
            if not stat.S_ISDIR(idx_st.st_mode):
                continue
            try:
                pkg_entries = _scandir_dir(idx_path, dry_run=dry_run)
            except OSError:
                continue
            for pkg_entry in pkg_entries:
                pkg_path = Path(pkg_entry.path)
                try:
                    pkg_st = pkg_entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(pkg_st.st_mode):
                    safe_remove_entry(pkg_path, dry_run=dry_run)
                    continue
                if not stat.S_ISDIR(pkg_st.st_mode):
                    continue
                ref_mtime = _dir_reference_mtime(
                    pkg_path, pkg_st.st_mtime, dry_run=dry_run
                )
                if max_age_days > 0 and (now - ref_mtime) > cutoff:
                    removed_bytes, removed_ok = _safe_remove_entry(
                        pkg_path, dry_run=dry_run
                    )
                    reclaimed += removed_bytes
                    if dry_run or removed_ok:
                        removed_trees += 1
                        removed_src_paths.add(pkg_path)

    cache_root = cargo_home / "registry" / "cache"
    if max_bytes > 0 and _is_plain_dir(cache_root):
        crate_records: list[tuple[float, str, Path, int, str]] = []
        try:
            idx_entries = _scandir_dir(cache_root, dry_run=dry_run)
        except OSError:
            idx_entries = []
        for idx_entry in idx_entries:
            idx_path = Path(idx_entry.path)
            if not _is_plain_dir(idx_path):
                continue
            try:
                files = _scandir_dir(idx_path, dry_run=dry_run)
            except OSError:
                continue
            for f_entry in files:
                try:
                    f_st = f_entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(f_st.st_mode):
                    safe_remove_entry(Path(f_entry.path), dry_run=dry_run)
                    continue
                if stat.S_ISREG(f_st.st_mode) and f_entry.name.endswith(".crate"):
                    crate_records.append(
                        (
                            f_st.st_mtime,
                            f_entry.name,
                            Path(f_entry.path),
                            f_st.st_size,
                            idx_entry.name,
                        )
                    )
        total_crate_bytes = sum(item[3] for item in crate_records)
        if total_crate_bytes > max_bytes:
            low_watermark = int(max_bytes * 0.8)
            crate_records.sort(key=lambda item: (item[0], item[1]))
            for _, crate_name, crate_path, crate_size, idx_name in crate_records:
                if total_crate_bytes <= low_watermark:
                    break
                crate_reclaimed, crate_ok = _safe_remove_entry(
                    crate_path, dry_run=dry_run
                )
                reclaimed += crate_reclaimed
                if dry_run or crate_ok:
                    total_crate_bytes -= crate_size
                    removed_crates += 1
                stem = crate_name.removesuffix(".crate")
                matching_src = cargo_home / "registry" / "src" / idx_name / stem
                if matching_src not in removed_src_paths and _is_plain_dir(
                    matching_src
                ):
                    src_reclaimed, src_ok = _safe_remove_entry(
                        matching_src, dry_run=dry_run
                    )
                    reclaimed += src_reclaimed
                    if dry_run or src_ok:
                        removed_trees += 1
                        removed_src_paths.add(matching_src)

    return {
        "present": True,
        "strategy": "cargo",
        "removedUnpackedTrees": removed_trees,
        "removedCrateArchives": removed_crates,
        "reclaimedBytes": reclaimed,
    }


def prune_npm_cache(
    npm_dir: Path,
    *,
    max_age_days: float,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
    now: float,
) -> dict:
    if not _is_plain_dir(npm_dir):
        return {"present": False, "strategy": "npm", "reclaimedBytes": 0}
    age_reclaimed = prune_expired_files(
        npm_dir / "_logs", max_age_days=max_age_days, dry_run=dry_run, now=now
    )
    reclaimed = age_reclaimed
    reset = False
    if idle and max_bytes > 0:
        current_bytes = tree_bytes(npm_dir, dry_run=dry_run)
        effective_bytes = (
            max(0, current_bytes - age_reclaimed) if dry_run else current_bytes
        )
        if effective_bytes > max_bytes:
            reset_reclaimed, reset_ok = _safe_clear_dir_contents(
                npm_dir, dry_run=dry_run
            )
            reclaimed = reset_reclaimed if dry_run else age_reclaimed + reset_reclaimed
            reset = True if dry_run else reset_ok
    return {
        "present": True,
        "strategy": "npm",
        "quotaReset": reset,
        "reclaimedBytes": reclaimed,
    }


def _resolve_plain_subpath(
    root: Path, rel: str, *, dry_run: bool
) -> tuple[Path | None, bool]:
    cur = root
    parts = Path(rel).parts
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return cur, False
        if not _is_plain_dir(cur):
            return None, True
        if not dry_run:
            _unlock_plain_dir_mode(cur)
    return cur / parts[-1], True


def prune_gradle_cache(
    gradle_dir: Path,
    *,
    max_age_days: float,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
    now: float,
) -> dict:
    if not _is_plain_dir(gradle_dir):
        return {"present": False, "strategy": "gradle", "reclaimedBytes": 0}
    if not idle:
        return {
            "present": True,
            "strategy": "gradle",
            "skipped": "active_containers",
            "reclaimedBytes": 0,
        }

    age_reclaimed = 0
    daemon_root = gradle_dir / "daemon"
    cutoff = max_age_days * 86400.0
    if max_age_days > 0 and _is_plain_dir(daemon_root):
        try:
            ver_entries = _scandir_dir(daemon_root, dry_run=dry_run)
        except OSError:
            ver_entries = []
        for ver_entry in ver_entries:
            ver_path = Path(ver_entry.path)
            if ver_entry.is_symlink():
                safe_remove_entry(ver_path, dry_run=dry_run)
                continue
            if not _is_plain_dir(ver_path):
                continue
            try:
                log_entries = _scandir_dir(ver_path, dry_run=dry_run)
            except OSError:
                continue
            for log_entry in log_entries:
                log_path = Path(log_entry.path)
                try:
                    st = log_entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    safe_remove_entry(log_path, dry_run=dry_run)
                elif (
                    stat.S_ISREG(st.st_mode)
                    and log_entry.name.endswith(".out.log")
                    and (now - st.st_mtime) > cutoff
                ):
                    age_reclaimed += safe_remove_entry(log_path, dry_run=dry_run)

    reclaimed = age_reclaimed
    reset = False
    if max_bytes > 0:
        current_bytes = tree_bytes(gradle_dir, dry_run=dry_run)
        effective_bytes = (
            max(0, current_bytes - age_reclaimed) if dry_run else current_bytes
        )
        if effective_bytes > max_bytes:
            reset_reclaimed = 0
            all_ok = True
            for sub_rel in GRADLE_RECLAIMABLE_SUBDIRS:
                sub_target, safe_intermediate = _resolve_plain_subpath(
                    gradle_dir, sub_rel, dry_run=dry_run
                )
                if sub_target is None:
                    continue
                if not safe_intermediate or sub_target.is_symlink():
                    removed_bytes, removed_ok = _safe_remove_entry(
                        sub_target, dry_run=dry_run
                    )
                    reset_reclaimed += removed_bytes
                    if not removed_ok:
                        all_ok = False
                elif _is_plain_dir(sub_target):
                    removed_bytes, removed_ok = _safe_clear_dir_contents(
                        sub_target, dry_run=dry_run
                    )
                    reset_reclaimed += removed_bytes
                    if not removed_ok:
                        all_ok = False
                elif not _path_absent(sub_target):
                    all_ok = False
            reclaimed = reset_reclaimed if dry_run else age_reclaimed + reset_reclaimed
            reset = True if dry_run else all_ok

    return {
        "present": True,
        "strategy": "gradle",
        "quotaReset": reset,
        "reclaimedBytes": reclaimed,
    }


def prune_idle_age_and_quota(
    pool_dir: Path,
    *,
    max_age_days: float,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
    now: float,
) -> dict:
    if not _is_plain_dir(pool_dir):
        return {"present": False, "strategy": "idle-age-and-quota", "reclaimedBytes": 0}
    if not idle:
        return {
            "present": True,
            "strategy": "idle-age-and-quota",
            "skipped": "active_containers",
            "reclaimedBytes": 0,
        }
    age_reclaimed = prune_expired_files(
        pool_dir, max_age_days=max_age_days, dry_run=dry_run, now=now
    )
    reclaimed = age_reclaimed
    reset = False
    if max_bytes > 0:
        current_bytes = tree_bytes(pool_dir, dry_run=dry_run)
        effective_bytes = (
            max(0, current_bytes - age_reclaimed) if dry_run else current_bytes
        )
        if effective_bytes > max_bytes:
            reset_reclaimed, reset_ok = _safe_clear_dir_contents(
                pool_dir, dry_run=dry_run
            )
            reclaimed = reset_reclaimed if dry_run else age_reclaimed + reset_reclaimed
            reset = True if dry_run else reset_ok
    return {
        "present": True,
        "strategy": "idle-age-and-quota",
        "quotaReset": reset,
        "reclaimedBytes": reclaimed,
    }


def prune_idle_quota_reset(
    pool_dir: Path,
    *,
    max_bytes: int,
    idle: bool,
    dry_run: bool,
) -> dict:
    if not _is_plain_dir(pool_dir):
        return {"present": False, "strategy": "idle-quota-reset", "reclaimedBytes": 0}
    if not idle:
        return {
            "present": True,
            "strategy": "idle-quota-reset",
            "skipped": "active_containers",
            "reclaimedBytes": 0,
        }
    reclaimed = 0
    reset = False
    if max_bytes > 0 and tree_bytes(pool_dir, dry_run=dry_run) > max_bytes:
        reclaimed, reset_ok = _safe_clear_dir_contents(pool_dir, dry_run=dry_run)
        reset = True if dry_run else reset_ok
    return {
        "present": True,
        "strategy": "idle-quota-reset",
        "quotaReset": reset,
        "reclaimedBytes": reclaimed,
    }


def report_manual_pool(pool_dir: Path) -> dict:
    if not _is_plain_dir(pool_dir):
        return {
            "present": False,
            "strategy": "manual",
            "sizeBytes": 0,
            "reclaimedBytes": 0,
        }
    return {
        "present": True,
        "strategy": "manual",
        "sizeBytes": tree_bytes(pool_dir, dry_run=True),
        "reclaimedBytes": 0,
    }


def _parse_target_override(spec: str) -> tuple[str, Path]:
    if "=" not in spec:
        raise argparse.ArgumentTypeError(f"expected ID=PATH, got {spec!r}")
    mount_id, raw_path = spec.split("=", 1)
    if not MOUNT_ID_RE.match(mount_id) or not raw_path:
        raise argparse.ArgumentTypeError(f"invalid target override: {spec!r}")
    return mount_id, Path(raw_path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="devcontainer-runtime prune-caches",
        description="Reclaim expired and over-quota entries across shared caches declared in cache-layout.json.",
    )
    parser.add_argument("--cache-layout", type=Path, default=None)
    parser.add_argument(
        "--target-override",
        action="append",
        default=[],
        type=_parse_target_override,
        metavar="ID=PATH",
        help="Override target directory path for a specific cache pool ID",
    )
    parser.add_argument("--max-age-days", type=float, default=None)
    parser.add_argument("--nix-max-bytes", type=int, default=None)
    parser.add_argument("--pool-max-bytes", type=int, default=None)
    parser.add_argument("--grace-seconds", type=float, default=DEFAULT_GRACE_SECONDS)
    parser.add_argument(
        "--idle",
        action="store_true",
        help="Run deep reclamation assuming no active containers mount these caches",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report reclaimable bytes without modifying files",
    )
    return parser


def run_prune(
    *,
    cache_layout_path: Path | None = None,
    target_overrides: dict[str, Path] | None = None,
    max_age_days: float | None = None,
    nix_max_bytes: int | None = None,
    pool_max_bytes: int | None = None,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    idle: bool = False,
    dry_run: bool = False,
    now: float | None = None,
    uv_bin: str | None | object = _AUTO_UV_BIN,
) -> dict:
    current = time.time() if now is None else now
    mounts = load_cache_layout(cache_layout_path)
    overrides = target_overrides or {}

    pools_report: dict[str, dict] = {}
    reset_pools: list[str] = []
    total_reclaimed = 0

    for item in mounts:
        mount_id = item["id"]
        target_dir = overrides.get(mount_id, Path(item["target"]))
        prune_spec = item["prune"]
        strategy = prune_spec["strategy"]

        default_age = float(prune_spec.get("maxAgeDays") or 30.0)
        entry_age = default_age if max_age_days is None else max_age_days

        raw_max_bytes = prune_spec.get("maxBytes")
        default_bytes = int(raw_max_bytes) if raw_max_bytes is not None else 0

        if strategy == "nix-tombstone":
            entry_max_bytes = default_bytes if nix_max_bytes is None else nix_max_bytes
            report = prune_nix_cache(
                target_dir,
                max_age_days=entry_age,
                max_bytes=entry_max_bytes,
                grace_seconds=grace_seconds,
                idle=idle,
                dry_run=dry_run,
                now=current,
            )
        elif strategy == "cargo":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_cargo_cache(
                target_dir,
                max_age_days=entry_age,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
                now=current,
            )
        elif strategy == "uv":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_uv_cache(
                target_dir,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
                uv_bin=uv_bin,
            )
        elif strategy == "npm":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_npm_cache(
                target_dir,
                max_age_days=entry_age,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
                now=current,
            )
        elif strategy == "gradle":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_gradle_cache(
                target_dir,
                max_age_days=entry_age,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
                now=current,
            )
        elif strategy == "idle-age-and-quota":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_idle_age_and_quota(
                target_dir,
                max_age_days=entry_age,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
                now=current,
            )
        elif strategy == "idle-quota-reset":
            entry_max_bytes = (
                default_bytes if pool_max_bytes is None else pool_max_bytes
            )
            report = prune_idle_quota_reset(
                target_dir,
                max_bytes=entry_max_bytes,
                idle=idle,
                dry_run=dry_run,
            )
        elif strategy == "manual":
            report = report_manual_pool(target_dir)
        else:
            raise ValueError(f"Unhandled strategy {strategy!r} for {mount_id}")

        pools_report[mount_id] = report
        total_reclaimed += int(report.get("reclaimedBytes", 0))
        if report.get("quotaReset"):
            reset_pools.append(mount_id)

    return {
        "dryRun": dry_run,
        "idle": idle,
        "reclaimedBytes": total_reclaimed,
        "resetPools": sorted(reset_pools),
        "pools": pools_report,
    }


def run_cli(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    for val in (
        args.max_age_days,
        args.nix_max_bytes,
        args.pool_max_bytes,
        args.grace_seconds,
    ):
        if val is not None and val < 0:
            print(
                "devcontainer-runtime prune-caches: thresholds must be non-negative",
                file=sys.stderr,
            )
            return 2

    summary = run_prune(
        cache_layout_path=args.cache_layout,
        target_overrides=dict(args.target_override),
        max_age_days=args.max_age_days,
        nix_max_bytes=args.nix_max_bytes,
        pool_max_bytes=args.pool_max_bytes,
        grace_seconds=args.grace_seconds,
        idle=args.idle,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, sort_keys=True))
    return 0
