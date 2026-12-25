#!/usr/bin/env python3
"""Offline contract, concurrency, and symlink-isolation tests for runtime cache discovery, publishing, and pruning."""

from __future__ import annotations

import argparse
import http.server
import importlib.machinery
import importlib.util
import json
import os
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
cache_gc: Any = None
state: Any = None


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    body_bytes = b""
    status_code = 200

    def do_GET(self) -> None:
        if self.path == "/nix-cache-info":
            self.send_response(self.status_code)
            self.send_header("Content-Type", "text/x-nix-cache-info")
            self.send_header("Content-Length", str(len(self.body_bytes)))
            self.end_headers()
            self.wfile.write(self.body_bytes)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _serve_http(body: bytes, status_code: int = 200):
    class Handler(_QuietHandler):
        pass

    Handler.body_bytes = body
    Handler.status_code = status_code
    server = _ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"127.0.0.1:{port}"


def _run_post_build_worker(args: tuple[str, str, str, str]) -> int:
    post_build_hook, cache_dir, out_path, drv_path = args
    env = dict(os.environ)
    env["DEVCONTAINER_NIX_CACHE_DEBUG"] = "1"
    env["OUT_PATHS"] = out_path
    if drv_path:
        env["DRV_PATH"] = drv_path
    else:
        env.pop("DRV_PATH", None)
    res = subprocess.run(
        [post_build_hook, "--cache-dir", cache_dir],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or res.stderr.strip():
        raise AssertionError(
            f"post-build worker failed (rc={res.returncode}): {res.stderr}"
        )
    return res.returncode


def test_discovery_and_probes(work_dir: Path) -> None:
    home = work_dir / "home"
    state_home = home / ".local" / "state"
    conf_file = state_home / "devcontainer" / "nix-local-cache.conf"
    hook_path = "/nix/store/mock-hook/bin/devcontainer-nix-post-build"

    base_env = {
        "HOME": str(home),
        "XDG_STATE_HOME": str(state_home),
    }

    def assert_cache_config(*expected_lines: str) -> None:
        lines = conf_file.read_text(encoding="utf-8").splitlines()
        assert lines == list(expected_lines), lines

    # 1. Unmounted cache dir and no explicit host endpoints -> no config file written.
    unmounted_cache = work_dir / "unmounted-nix-cache"
    unmounted_cache.mkdir(parents=True)
    assert not state.refresh_local_cache(
        base_env,
        mounts=set(),
        post_build_hook=hook_path,
        shared_cache_dir=unmounted_cache,
    )
    assert not conf_file.exists()

    # 2. Writable mounted shared cache initializes structure, sweeps stale .tmp, and wires hook.
    rw_cache = work_dir / "rw-nix-cache"
    shared_uri = f"file://{rw_cache}?trusted=1&priority=10"
    hook_line = f"post-build-hook = {hook_path}"
    (rw_cache / ".staging").mkdir(parents=True)
    stale_tmp = rw_cache / ".staging" / "nar-deadbeef.tmp"
    stale_tmp.write_bytes(b"partial")
    old_ts = time.time() - (state.STAGING_MAX_AGE_SECONDS + 120)
    os.utime(stale_tmp, (old_ts, old_ts))

    assert state.refresh_local_cache(
        base_env,
        mounts={rw_cache},
        post_build_hook=hook_path,
        has_external_net=True,
        shared_cache_dir=rw_cache,
    )
    assert (rw_cache / "nix-cache-info").is_file()
    for sub in state.SHARED_CACHE_SUBDIRS:
        assert (rw_cache / sub).is_dir(), sub
    assert not stale_tmp.exists(), "Expected stale .staging/*.tmp to be swept"
    assert_cache_config(
        f"extra-substituters = {shared_uri}", hook_line, "fallback = true"
    )

    assert state.refresh_local_cache(
        base_env,
        mounts={rw_cache},
        post_build_hook=hook_path,
        has_external_net=False,
        shared_cache_dir=rw_cache,
    )
    assert_cache_config(f"substituters = {shared_uri}", hook_line, "fallback = true")

    # 3. Read-only mount: incomplete directory is skipped; initialized directory enables read-only substituter without hook.
    ro_incomplete = work_dir / "ro-incomplete"
    ro_incomplete.mkdir()
    os.chmod(ro_incomplete, 0o555)
    try:
        assert not state.refresh_local_cache(
            base_env,
            mounts={ro_incomplete},
            post_build_hook=hook_path,
            shared_cache_dir=ro_incomplete,
        )
        assert not conf_file.exists()
    finally:
        os.chmod(ro_incomplete, 0o755)

    os.chmod(rw_cache, 0o555)
    try:
        assert state.refresh_local_cache(
            base_env,
            mounts={rw_cache},
            post_build_hook=hook_path,
            has_external_net=True,
            shared_cache_dir=rw_cache,
        )
        assert_cache_config(f"extra-substituters = {shared_uri}", "fallback = true")
    finally:
        os.chmod(rw_cache, 0o755)

    # 4. Host cache endpoints are opt-in: live servers are ignored unless explicitly passed.
    fake_srv, fake_addr = _serve_http(b"<html>not a nix cache</html>\n")
    valid_srv, valid_addr = _serve_http(
        b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 30\n"
    )
    oranc_srv, oranc_addr = _serve_http(b"ok\n")
    try:
        assert not state.refresh_local_cache(
            base_env,
            mounts=set(),
            post_build_hook=hook_path,
            shared_cache_dir=unmounted_cache,
        )
        assert not conf_file.exists()

        env_fake = {
            **base_env,
            "DEVCONTAINER_HOST_STORE_CACHE_ADDR": fake_addr,
        }
        assert not state.refresh_local_cache(
            env_fake,
            mounts=set(),
            post_build_hook=hook_path,
            shared_cache_dir=unmounted_cache,
        )

        env_oranc_only = {
            **base_env,
            "DEVCONTAINER_LOCAL_CACHE_ADDR": oranc_addr,
        }
        assert state.refresh_local_cache(
            env_oranc_only,
            mounts=set(),
            post_build_hook=hook_path,
            shared_cache_dir=unmounted_cache,
        )
        base_repos = (
            "ghcr.io/hellodword/nixos-config-cache",
            "ghcr.io/hellodword/devcontainers-nix-cache",
        )
        private_repos = (
            *base_repos,
            "ghcr.io/hellodword/devcontainers-nix-cache-private",
        )
        configured_repos = state.local_cache_repositories()
        assert configured_repos in {base_repos, private_repos}, configured_repos
        oranc_uris = " ".join(
            f"http://{oranc_addr}/{repo}" for repo in configured_repos
        )
        assert_cache_config(f"extra-substituters = {oranc_uris}", "fallback = true")

        env_both = {
            **base_env,
            "DEVCONTAINER_HOST_STORE_CACHE_ADDR": valid_addr,
            "DEVCONTAINER_LOCAL_CACHE_ADDR": oranc_addr,
        }
        assert state.refresh_local_cache(
            env_both,
            mounts={rw_cache},
            post_build_hook=hook_path,
            shared_cache_dir=rw_cache,
        )
        assert_cache_config(
            f"extra-substituters = {shared_uri} http://{valid_addr}?trusted=1&priority=20 {oranc_uris}",
            hook_line,
            "fallback = true",
        )
    finally:
        fake_srv.shutdown()
        valid_srv.shutdown()
        oranc_srv.shutdown()


def test_concurrent_single_path_publish(
    work_dir: Path,
    *,
    post_build_hook: Path,
    nix_bin: Path,
    sample_store_path: Path,
) -> None:
    resolved_sample = sample_store_path.resolve()
    assert str(resolved_sample).startswith("/nix/store/"), resolved_sample
    store_root = "/" + "/".join(resolved_sample.parts[1:4])
    store_hash = Path(store_root).name.split("-", 1)[0]

    cache_dir = work_dir / "concurrent-nix-cache"
    cache_dir.mkdir(parents=True)
    hook_str = str(post_build_hook)

    # Filtering check: allowSubstitutes = false derivation must be skipped.
    no_subst_drv = work_dir / "local-only.drv"
    no_subst_drv.write_text(
        'Derive([("out","/nix/store/00000000000000000000000000000000-x","","")],[],[],'
        '"x86_64-linux","/bin/sh",[],[("allowSubstitutes",""),("name","x")])',
        encoding="utf-8",
    )
    _run_post_build_worker((hook_str, str(cache_dir), store_root, str(no_subst_drv)))
    assert not (cache_dir / f"{store_hash}.narinfo").exists()

    # 8 concurrent workers publishing the same glibc-referencing store path into an empty cache.
    tasks = [(hook_str, str(cache_dir), store_root, "") for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_run_post_build_worker, tasks))
    assert all(code == 0 for code in results), results

    narinfo_path = cache_dir / f"{store_hash}.narinfo"
    assert narinfo_path.is_file()
    assert os.lstat(narinfo_path).st_nlink == 1
    assert list((cache_dir / ".staging").glob("*.tmp")) == []

    nar_files = list((cache_dir / "nar").glob("*.nar.zst"))
    assert len(nar_files) == 1
    assert os.lstat(nar_files[0]).st_nlink == 1

    # End-to-end NAR reuse: backdating an existing NAR and republishing refreshes its timestamp.
    ancient_nar_ts = time.time() - 7200.0
    os.utime(nar_files[0], (ancient_nar_ts, ancient_nar_ts))
    narinfo_path.unlink()
    before_republish = time.time() - 1.0
    _run_post_build_worker((hook_str, str(cache_dir), store_root, ""))
    assert narinfo_path.is_file()
    reused_nar_st = os.lstat(nar_files[0])
    assert max(reused_nar_st.st_ctime, reused_nar_st.st_mtime) >= before_republish

    # Verify Nix itself parses and validates the published entry in a read-only file:// store.
    xdg_cache = work_dir / "nix-client-cache"
    xdg_cache.mkdir(parents=True, exist_ok=True)
    verify_env = os.environ | {"XDG_CACHE_HOME": str(xdg_cache)}
    ro_dirs = [cache_dir, *(cache_dir / sub for sub in state.SHARED_CACHE_SUBDIRS)]
    for d in ro_dirs:
        os.chmod(d, 0o555)
    try:
        info_out = subprocess.check_output(
            [
                str(nix_bin),
                "--extra-experimental-features",
                "nix-command",
                "path-info",
                "--store",
                f"file://{cache_dir}",
                "--json",
                "--json-format",
                "1",
                store_root,
            ],
            env=verify_env,
            text=True,
            stderr=subprocess.PIPE,
        )
    finally:
        for d in ro_dirs:
            os.chmod(d, 0o755)
    parsed = json.loads(info_out)
    assert store_root in parsed, parsed
    assert parsed[store_root]["narSize"] > 0


def _load_python_script(module_name: str, script_path: Path) -> Any:
    loader = importlib.machinery.SourceFileLoader(module_name, str(script_path))
    spec = importlib.util.spec_from_loader(module_name, loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_post_build_large_drv_and_stderr_drain(
    work_dir: Path,
    *,
    post_build_hook: Path,
    sample_store_path: Path,
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    post_build = _load_python_script(
        "devcontainer_nix_post_build_test", post_build_hook
    )

    resolved_sample = sample_store_path.resolve()
    store_root = "/" + "/".join(resolved_sample.parts[1:4])
    store_hash = Path(store_root).name.split("-", 1)[0]

    # 1. Large (>512 KiB) .drv files with allowSubstitutes disabled near the end must be detected.
    padding = "x" * 600_000
    large_no_subst_drv = work_dir / "large-no-subst.drv"
    large_no_subst_drv.write_text(
        f'Derive([("out","{store_root}","","")],[],[],"x86_64-linux","/bin/sh",[],'
        f'[("pad","{padding}"),("allowSubstitutes","false"),("name","x")])',
        encoding="utf-8",
    )
    large_structured_drv = work_dir / "large-structured-no-subst.drv"
    large_structured_drv.write_text(
        f'Derive([("out","{store_root}","","")],[],[],"x86_64-linux","/bin/sh",[],'
        f'[("pad","{padding}"),("__json","{{\\"allowSubstitutes\\": false}}")])',
        encoding="utf-8",
    )
    large_ok_drv = work_dir / "large-ok.drv"
    large_ok_drv.write_text(
        f'Derive([("out","{store_root}","","")],[],[],"x86_64-linux","/bin/sh",[],'
        f'[("pad","{padding}"),("name","x")])',
        encoding="utf-8",
    )
    assert post_build.drv_disables_substitutes(str(large_no_subst_drv)) is True
    assert post_build.drv_disables_substitutes(str(large_structured_drv)) is True
    assert post_build.drv_disables_substitutes(str(large_ok_drv)) is False
    assert post_build.drv_disables_substitutes(str(work_dir / "missing.drv")) is False

    # End-to-end hook skips publishing when a >512 KiB .drv disables substitutes at the end.
    skip_cache = work_dir / "skip-large-drv-cache"
    skip_cache.mkdir()
    _run_post_build_worker(
        (str(post_build_hook), str(skip_cache), store_root, str(large_no_subst_drv))
    )
    assert not (skip_cache / f"{store_hash}.narinfo").exists()

    # Unreadable or over-limit existing .drv fails closed.
    unreadable_drv = work_dir / "unreadable.drv"
    unreadable_drv.write_text("Derive(...)", encoding="utf-8")
    os.chmod(unreadable_drv, 0o000)
    try:
        assert post_build.drv_disables_substitutes(str(unreadable_drv)) is True
    finally:
        os.chmod(unreadable_drv, 0o644)

    orig_limit = post_build.MAX_DRV_INSPECT_BYTES
    post_build.MAX_DRV_INSPECT_BYTES = 1024
    try:
        assert post_build.drv_disables_substitutes(str(large_ok_drv)) is True
    finally:
        post_build.MAX_DRV_INSPECT_BYTES = orig_limit

    # 2. >64 KiB stderr from both dump-path and zstd must drain concurrently without deadlock.
    fake_nix = work_dir / "fake-nix"
    fake_nix.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "sys.stderr.buffer.write(b'D' * 262144)\n"
        "sys.stderr.buffer.flush()\n"
        "if os.environ.get('FAIL_DUMP') == '1':\n"
        "    raise SystemExit(2)\n"
        "sys.stdout.buffer.write(b'nar-stream-payload')\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    os.chmod(fake_nix, 0o755)

    fake_zstd = work_dir / "fake-zstd"
    fake_zstd.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "sys.stderr.buffer.write(b'Z' * 262144)\n"
        "sys.stderr.buffer.flush()\n"
        "data = sys.stdin.buffer.read()\n"
        "if os.environ.get('FAIL_ZSTD') == '1':\n"
        "    raise SystemExit(3)\n"
        "sys.stdout.buffer.write(data)\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    os.chmod(fake_zstd, 0o755)

    staging_dir = work_dir / "stderr-staging"
    staging_dir.mkdir()
    orig_nix_bin = post_build.NIX_BIN
    orig_zstd_bin = post_build.ZSTD_BIN
    post_build.NIX_BIN = str(fake_nix)
    post_build.ZSTD_BIN = str(fake_zstd)
    try:
        tmp_nar, file_nix32, file_size = post_build.dump_and_compress_nar(
            store_root, staging_dir, {}
        )
        try:
            assert file_size == len(b"nar-stream-payload"), file_size
            assert len(file_nix32) == 52, file_nix32
            assert tmp_nar.read_bytes() == b"nar-stream-payload"
        finally:
            tmp_nar.unlink(missing_ok=True)

        try:
            post_build.dump_and_compress_nar(
                store_root, staging_dir, {"FAIL_DUMP": "1"}
            )
        except RuntimeError as exc:
            assert "nix store dump-path failed (2)" in str(exc), exc
            assert len(str(exc)) <= post_build.STDERR_CAPTURE_LIMIT + 128
        else:
            raise AssertionError("Expected RuntimeError when dump-path fails")

        try:
            post_build.dump_and_compress_nar(
                store_root, staging_dir, {"FAIL_ZSTD": "1"}
            )
        except RuntimeError as exc:
            assert "zstd failed (3)" in str(exc), exc
            assert len(str(exc)) <= post_build.STDERR_CAPTURE_LIMIT + 128
        else:
            raise AssertionError("Expected RuntimeError when zstd fails")

        assert list(staging_dir.glob("*.tmp")) == []
    finally:
        post_build.NIX_BIN = orig_nix_bin
        post_build.ZSTD_BIN = orig_zstd_bin


def test_prune_caches_and_symlink_safety(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    layout_path = REPO_ROOT / "data" / "cache-layout.json"
    mounts = cache_gc.load_cache_layout(layout_path)
    assert cache_gc.load_cache_layout() == mounts

    raw_layout = json.loads(layout_path.read_text(encoding="utf-8"))
    v1_file = work_dir / "layout-v1.json"
    v1_file.write_text(json.dumps({"version": 1, **raw_layout}), encoding="utf-8")
    assert cache_gc.load_cache_layout(v1_file) == mounts
    for idx, bad_ver in enumerate((True, None, 2)):
        bad_file = work_dir / f"layout-bad-{idx}.json"
        bad_file.write_text(
            json.dumps({"version": bad_ver, **raw_layout}), encoding="utf-8"
        )
        try:
            cache_gc.load_cache_layout(bad_file)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for version={bad_ver!r}")

    sentinel_dir = work_dir / "host-sentinel"
    sentinel_dir.mkdir(parents=True, exist_ok=True)
    sentinel_file = sentinel_dir / "secret.key"
    sentinel_file.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
    os.chmod(sentinel_file, 0o600)

    pools_root = work_dir / "pools"
    overrides = {item["id"]: pools_root / item["id"] for item in mounts}

    nix_cache = overrides["nix"]
    (nix_cache / "nar").mkdir(parents=True)
    (nix_cache / "realisations").mkdir()
    (nix_cache / "log").mkdir()
    (nix_cache / ".staging").mkdir()
    (nix_cache / "nix-cache-info").write_text(
        state.NIX_CACHE_INFO_TEXT, encoding="utf-8"
    )

    real_now = time.time()
    now = real_now + 45 * 86400.0
    old_mtime = now - 45 * 86400.0
    recent_mtime = now - 2 * 86400.0

    shared_nar = nix_cache / "nar" / ("a" * 52 + ".nar.zst")
    orphan_nar = nix_cache / "nar" / ("b" * 52 + ".nar.zst")
    fresh_writer_nar = nix_cache / "nar" / ("c" * 52 + ".nar.zst")
    for nar in (shared_nar, orphan_nar):
        nar.write_bytes(b"x" * 4096)
        os.utime(nar, (old_mtime, old_mtime))
    fresh_writer_nar.write_bytes(b"x" * 4096)
    os.utime(fresh_writer_nar, (now + 500.0, now + 500.0))

    os.symlink(sentinel_file, nix_cache / "nar" / "evil-link.nar.zst")

    old_shared_info = nix_cache / ("1" * 32 + ".narinfo")
    new_shared_info = nix_cache / ("2" * 32 + ".narinfo")
    old_orphan_info = nix_cache / ("3" * 32 + ".narinfo")

    old_shared_info.write_text(
        f"StorePath: /nix/store/{'1' * 32}-old\nURL: nar/{shared_nar.name}\n",
        encoding="utf-8",
    )
    new_shared_info.write_text(
        f"StorePath: /nix/store/{'2' * 32}-new\nURL: nar/{shared_nar.name}\n",
        encoding="utf-8",
    )
    old_orphan_info.write_text(
        f"StorePath: /nix/store/{'3' * 32}-orphan\nURL: nar/{orphan_nar.name}\n",
        encoding="utf-8",
    )
    os.utime(old_shared_info, (old_mtime, old_mtime))
    os.utime(new_shared_info, (recent_mtime, recent_mtime))
    os.utime(old_orphan_info, (old_mtime, old_mtime))

    gomod_ro = overrides["go-mod"] / "example.com" / "pkg@v1.0.0"
    gomod_ro.mkdir(parents=True)
    (gomod_ro / "mod.go").write_bytes(b"g" * 8192)
    os.symlink(sentinel_dir, gomod_ro / "escape-dir")
    os.chmod(gomod_ro, 0o555)

    cargo_home = overrides["cargo"]
    old_crate_src = cargo_home / "registry" / "src" / "index-1" / "serde-1.0.0"
    new_crate_src = cargo_home / "registry" / "src" / "index-1" / "tokio-1.0.0"
    old_crate_src.mkdir(parents=True)
    new_crate_src.mkdir(parents=True)
    (old_crate_src / ".cargo-ok").write_text("", encoding="utf-8")
    (old_crate_src / "lib.rs").write_bytes(b"r" * 2048)
    (new_crate_src / ".cargo-ok").write_text("", encoding="utf-8")
    os.symlink(sentinel_file, old_crate_src / "sentinel-link")
    os.utime(old_crate_src / ".cargo-ok", (old_mtime, old_mtime))
    os.utime(old_crate_src, (old_mtime, old_mtime))
    os.utime(new_crate_src / ".cargo-ok", (recent_mtime, recent_mtime))
    os.utime(new_crate_src, (recent_mtime, recent_mtime))

    pip_old = overrides["pip"] / "http-v2" / "old.whl"
    pip_new = overrides["pip"] / "http-v2" / "new.whl"
    pip_old.parent.mkdir(parents=True)
    pip_old.write_bytes(b"p" * 512)
    pip_new.write_bytes(b"p" * 256)
    os.utime(pip_old, (old_mtime, old_mtime))
    os.utime(pip_new, (recent_mtime, recent_mtime))

    gradle_old_log = overrides["gradle"] / "daemon" / "8.10" / "daemon-1.out.log"
    gradle_cached_jar = overrides["gradle"] / "caches" / "modules-2" / "heavy.jar"
    gradle_props = overrides["gradle"] / "gradle.properties"
    gradle_init = overrides["gradle"] / "init.d" / "custom.gradle"
    gradle_old_log.parent.mkdir(parents=True)
    gradle_cached_jar.parent.mkdir(parents=True)
    gradle_init.parent.mkdir(parents=True)
    gradle_old_log.write_bytes(b"l" * 512)
    gradle_cached_jar.write_bytes(b"j" * 2048)
    gradle_props.write_text("org.gradle.jvmargs=-Xmx2g\n", encoding="utf-8")
    gradle_init.write_text("// user init script\n", encoding="utf-8")
    os.utime(gradle_old_log, (old_mtime, old_mtime))
    os.utime(gradle_cached_jar, (recent_mtime, recent_mtime))

    gobuild_locked = overrides["go-build"] / "locked-subdir"
    gobuild_locked.mkdir(parents=True)
    (gobuild_locked / "entry").write_bytes(b"x" * 2048)
    os.chmod(gobuild_locked, 0o000)

    chromium_pack = (
        overrides["chromium-git"]
        / "chromium.googlesource.com-chromium-src"
        / "objects"
        / "pack"
        / "pack-1.pack"
    )
    chromium_pack.parent.mkdir(parents=True)
    chromium_pack.write_bytes(b"c" * 16384)
    os.utime(chromium_pack, (old_mtime, old_mtime))

    # Pass 1 (online mode): old narinfos move to tombstones; orphan_nar stays alive during grace window;
    # idle-only pools and manual chromium-git remain untouched.
    online_res = cache_gc.run_prune(
        cache_layout_path=layout_path,
        target_overrides=overrides,
        max_age_days=30.0,
        nix_max_bytes=0,
        pool_max_bytes=1024,
        grace_seconds=600.0,
        idle=False,
        dry_run=False,
        now=now,
        uv_bin=None,
    )
    assert online_res["pools"]["nix"]["tombstonedNarinfos"] == 2, online_res
    assert not old_orphan_info.exists()
    assert orphan_nar.exists()
    assert shared_nar.exists()
    assert old_crate_src.exists()
    assert gomod_ro.exists()
    assert pip_old.exists()
    assert gradle_old_log.exists()
    assert chromium_pack.exists()
    assert online_res["pools"]["chromium-git"]["sizeBytes"] == 16384

    # Pass 2 (online mode after grace window): expired tombstones and orphan_nar are reclaimed;
    # shared_nar and fresh_writer_nar survive.
    online_after_grace = cache_gc.run_prune(
        cache_layout_path=layout_path,
        target_overrides=overrides,
        max_age_days=30.0,
        nix_max_bytes=0,
        pool_max_bytes=1024,
        grace_seconds=600.0,
        idle=False,
        dry_run=False,
        now=now + 601.0,
        uv_bin=None,
    )
    assert online_after_grace["pools"]["nix"]["removedNars"] == 1, online_after_grace
    assert not orphan_nar.exists()
    assert shared_nar.exists()
    assert fresh_writer_nar.exists()

    try:
        # Dry-run idle check must not mutate permissions on locked directories.
        cache_gc.run_prune(
            cache_layout_path=layout_path,
            target_overrides=overrides,
            max_age_days=30.0,
            nix_max_bytes=0,
            pool_max_bytes=1024,
            grace_seconds=600.0,
            idle=True,
            dry_run=True,
            now=now + 602.0,
            uv_bin=None,
        )
        assert stat.S_IMODE(os.lstat(gobuild_locked).st_mode) == 0

        # Pass 3 (idle mode): sweeps unreferenced fresh_writer_nar, removes expired Cargo src, pip wheel,
        # and Gradle daemon log, clears over-quota Gradle cache subdirs while preserving user config,
        # resets over-quota 0555 GOMODCACHE, preserves manual chromium-git pack, and leaves sentinel untouched.
        idle_res = cache_gc.run_prune(
            cache_layout_path=layout_path,
            target_overrides=overrides,
            max_age_days=30.0,
            nix_max_bytes=0,
            pool_max_bytes=1024,
            grace_seconds=600.0,
            idle=True,
            dry_run=False,
            now=now + 602.0,
            uv_bin=None,
        )
    finally:
        if gobuild_locked.exists():
            os.chmod(gobuild_locked, 0o700)
    assert not fresh_writer_nar.exists()
    assert shared_nar.exists()
    assert not old_crate_src.exists()
    assert new_crate_src.exists()
    assert "go-mod" in idle_res["resetPools"], idle_res
    assert "go-build" in idle_res["resetPools"], idle_res
    assert "gradle" in idle_res["resetPools"], idle_res
    assert not gomod_ro.exists()
    assert not gobuild_locked.exists()
    assert not pip_old.exists()
    assert pip_new.exists()
    assert not gradle_old_log.exists()
    assert not gradle_cached_jar.exists()
    assert gradle_props.read_text(encoding="utf-8") == "org.gradle.jvmargs=-Xmx2g\n"
    assert gradle_init.read_text(encoding="utf-8") == "// user init script\n"
    assert chromium_pack.exists(), (
        "Manual chromium-git bare pack must not be auto-deleted"
    )
    assert idle_res["pools"]["chromium-git"]["sizeBytes"] == 16384

    assert sentinel_file.read_text(encoding="utf-8") == "DO_NOT_TOUCH\n"
    assert stat.S_IMODE(os.lstat(sentinel_file).st_mode) == 0o600


def test_internal_symlinks_and_archive_mtime(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    sentinel_dir = work_dir / "host-sentinel"
    sentinel_dir.mkdir()
    sentinel_file = sentinel_dir / "secret.key"
    sentinel_file.write_text("KEEP\n", encoding="utf-8")

    pool_dir = work_dir / "playwright"
    lib_dir = pool_dir / "chromium-1" / "lib"
    fw_ver = pool_dir / "app" / "Frameworks" / "Foo.framework" / "Versions" / "A"
    archive_dir = pool_dir / "archive-bundle"
    escape_sub = pool_dir / "sub"
    for directory in (lib_dir, fw_ver, archive_dir, escape_sub):
        directory.mkdir(parents=True)

    real_now = time.time()
    future_now = real_now + 61 * 86400.0
    fresh_mtime = future_now - 2 * 86400.0

    fresh_lib = lib_dir / "libfoo.so.1"
    fresh_lib.write_bytes(b"l" * 256)
    os.utime(fresh_lib, (fresh_mtime, fresh_mtime))
    internal_rel_link = lib_dir / "libfoo.so"
    os.symlink("libfoo.so.1", internal_rel_link)

    fw_bin = fw_ver / "Foo"
    fw_bin.write_bytes(b"f" * 128)
    os.utime(fw_bin, (fresh_mtime, fresh_mtime))
    fw_current = fw_ver.parent / "Current"
    os.symlink("A", fw_current)
    fw_top_link = fw_ver.parent.parent / "Foo"
    os.symlink("Versions/Current/Foo", fw_top_link)

    internal_abs_link = pool_dir / "abs-libfoo.so"
    os.symlink(str(fresh_lib.resolve()), internal_abs_link)

    # Freshly extracted archive file carrying a 1-year-old upstream mtime (st_ctime == real_now).
    archive_file = archive_dir / "browser.bin"
    archive_file.write_bytes(b"a" * 512)
    upstream_old_mtime = real_now - 365 * 86400.0
    os.utime(archive_file, (upstream_old_mtime, upstream_old_mtime))
    archive_link = archive_dir / "browser"
    os.symlink("browser.bin", archive_link)
    archive_dir_link = pool_dir / "active-archive"
    os.symlink("archive-bundle", archive_dir_link)

    escape_abs = pool_dir / "escape-abs"
    os.symlink(sentinel_file, escape_abs)
    escape_rel = escape_sub / "escape-rel"
    os.symlink("../../host-sentinel/secret.key", escape_rel)
    bounce_link = pool_dir / "bounce"
    os.symlink(
        f"../{pool_dir.name}/chromium-1/lib/libfoo.so.1",
        bounce_link,
    )
    dangling_link = pool_dir / "dangling"
    os.symlink("does-not-exist.bin", dangling_link)
    loop_a = pool_dir / "loop-a"
    loop_b = pool_dir / "loop-b"
    os.symlink("loop-b", loop_a)
    os.symlink("loop-a", loop_b)

    # Dry-run leaves every symlink and file untouched.
    dry_res = cache_gc.prune_idle_age_and_quota(
        pool_dir,
        max_age_days=60.0,
        max_bytes=0,
        idle=True,
        dry_run=True,
        now=real_now + 10 * 86400.0,
    )
    assert dry_res["reclaimedBytes"] == 0, dry_res
    for link in (escape_abs, escape_rel, bounce_link, dangling_link, loop_a, loop_b):
        assert link.is_symlink(), link

    # 10 days after extraction: archive file with 365d-old mtime survives due to local st_ctime;
    # valid internal symlinks survive; escaping, bounce, dangling, and loop symlinks are removed.
    res_10d = cache_gc.prune_idle_age_and_quota(
        pool_dir,
        max_age_days=60.0,
        max_bytes=0,
        idle=True,
        dry_run=False,
        now=real_now + 10 * 86400.0,
    )
    assert res_10d["reclaimedBytes"] == 0, res_10d
    assert archive_file.is_file()
    assert archive_link.is_symlink()
    assert archive_dir_link.is_symlink()
    for link in (internal_rel_link, fw_current, fw_top_link, internal_abs_link):
        assert link.is_symlink(), link
    for link in (escape_abs, escape_rel, bounce_link, dangling_link, loop_a, loop_b):
        assert not link.is_symlink() and not link.exists(), link
    assert sentinel_file.read_text(encoding="utf-8") == "KEEP\n"

    # 61 days after extraction: archive file expires, its now-broken internal symlink, empty parent
    # directory, and directory symlink pointing to that removed directory are cleaned up;
    # fresh library and its internal symlinks remain intact.
    res_61d = cache_gc.prune_idle_age_and_quota(
        pool_dir,
        max_age_days=60.0,
        max_bytes=0,
        idle=True,
        dry_run=False,
        now=future_now,
    )
    assert res_61d["reclaimedBytes"] == 512, res_61d
    assert not archive_file.exists()
    assert not archive_link.is_symlink()
    assert not archive_dir.exists()
    assert not archive_dir_link.is_symlink()
    assert fresh_lib.is_file()
    for link in (internal_rel_link, fw_current, fw_top_link, internal_abs_link):
        assert link.is_symlink(), link


def test_nix_gc_safety_nar_reuse_and_quota(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    real_now = time.time()
    past_grace_now = real_now + 3600.0

    def mk_nix_cache(name: str) -> Path:
        root = work_dir / name
        (root / "nar").mkdir(parents=True)
        (root / ".staging").mkdir()
        (root / "nix-cache-info").write_text(
            state.NIX_CACHE_INFO_TEXT, encoding="utf-8"
        )
        return root

    # 1. Incomplete scan of staging_dir or cache_dir must prevent NAR deletion.
    scan_cache = mk_nix_cache("scan-error")
    orphan_nar = scan_cache / "nar" / ("d" * 52 + ".nar.zst")
    orphan_nar.write_bytes(b"n" * 1024)
    os.chmod(scan_cache / ".staging", 0o000)
    try:
        res_staging_err = cache_gc.prune_nix_cache(
            scan_cache,
            max_age_days=30.0,
            max_bytes=0,
            grace_seconds=600.0,
            idle=False,
            dry_run=False,
            now=past_grace_now,
        )
        assert res_staging_err["removedNars"] == 0, res_staging_err
        assert orphan_nar.is_file()
    finally:
        os.chmod(scan_cache / ".staging", 0o755)

    os.chmod(scan_cache, 0o000)
    try:
        res_cache_err = cache_gc.prune_nix_cache(
            scan_cache,
            max_age_days=30.0,
            max_bytes=0,
            grace_seconds=600.0,
            idle=False,
            dry_run=False,
            now=past_grace_now,
        )
        assert res_cache_err["removedNars"] == 0, res_cache_err
    finally:
        os.chmod(scan_cache, 0o755)
    assert orphan_nar.is_file()

    # 2. Unparseable regular .narinfo must block NAR sweeping.
    corrupt_info = scan_cache / ("9" * 32 + ".narinfo")
    corrupt_info.write_text("StorePath: /nix/store/truncated\n", encoding="utf-8")
    res_corrupt = cache_gc.prune_nix_cache(
        scan_cache,
        max_age_days=30.0,
        max_bytes=0,
        grace_seconds=600.0,
        idle=True,
        dry_run=False,
        now=past_grace_now,
    )
    assert res_corrupt["removedNars"] == 0, res_corrupt
    assert orphan_nar.is_file()
    corrupt_info.unlink()

    # Unparseable active tombstone within grace window must also block online NAR sweeping.
    corrupt_tomb = scan_cache / ".staging" / ("gc-" + "8" * 32 + ".narinfo")
    corrupt_tomb.write_text(
        "StorePath: /nix/store/corrupt-tombstone\n", encoding="utf-8"
    )
    os.utime(corrupt_tomb, (past_grace_now - 10.0, past_grace_now - 10.0))
    res_corrupt_tomb = cache_gc.prune_nix_cache(
        scan_cache,
        max_age_days=30.0,
        max_bytes=0,
        grace_seconds=600.0,
        idle=False,
        dry_run=False,
        now=past_grace_now,
    )
    assert res_corrupt_tomb["removedNars"] == 0, res_corrupt_tomb
    assert orphan_nar.is_file()
    corrupt_tomb.unlink()

    # 3. Failed online tombstoning / idle unlinking keeps .narinfo surviving and protects its NAR.
    tomb_cache = mk_nix_cache("tombstone-fail")
    protected_nar = tomb_cache / "nar" / ("e" * 52 + ".nar.zst")
    protected_nar.write_bytes(b"p" * 1024)
    old_info = tomb_cache / ("4" * 32 + ".narinfo")
    old_info.write_text(
        f"StorePath: /nix/store/{'4' * 32}-old\nURL: nar/{protected_nar.name}\n",
        encoding="utf-8",
    )
    old_ts = past_grace_now - 45 * 86400.0
    os.utime(old_info, (old_ts, old_ts))

    os.chmod(tomb_cache, 0o555)
    try:
        res_online_fail = cache_gc.prune_nix_cache(
            tomb_cache,
            max_age_days=30.0,
            max_bytes=0,
            grace_seconds=600.0,
            idle=False,
            dry_run=False,
            now=past_grace_now,
        )
        assert res_online_fail["tombstonedNarinfos"] == 0, res_online_fail
        assert res_online_fail["evictedNarinfos"] == 0, res_online_fail
        assert res_online_fail["survivingNarinfos"] == 1, res_online_fail
        assert res_online_fail["removedNars"] == 0, res_online_fail
        assert old_info.is_file()
        assert protected_nar.is_file()

        res_idle_fail = cache_gc.prune_nix_cache(
            tomb_cache,
            max_age_days=30.0,
            max_bytes=0,
            grace_seconds=600.0,
            idle=True,
            dry_run=False,
            now=past_grace_now,
        )
        assert res_idle_fail["removedNarinfos"] == 0, res_idle_fail
        assert res_idle_fail["survivingNarinfos"] == 1, res_idle_fail
        assert res_idle_fail["removedNars"] == 0, res_idle_fail
        assert old_info.is_file()
        assert protected_nar.is_file()
    finally:
        os.chmod(tomb_cache, 0o755)

    # 4. NAR reuse refreshes timestamps into a fresh grace window and retries if concurrently unlinked.
    reuse_cache = mk_nix_cache("nar-reuse")
    reused_nar = reuse_cache / "nar" / ("f" * 52 + ".nar.zst")
    reused_nar.write_bytes(b"payload-v1")
    ancient_ts = real_now - 7200.0
    os.utime(reused_nar, (ancient_ts, ancient_ts))

    fd, tmp_reuse = state.create_staging_temp(reuse_cache / ".staging", "nar", 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(b"payload-v1")
    before_refresh = time.time() - 1.0
    created = state.publish_immutable_file(tmp_reuse, reused_nar, refresh_existing=True)
    assert created is False
    assert not tmp_reuse.exists()
    refreshed_st = os.lstat(reused_nar)
    assert max(refreshed_st.st_ctime, refreshed_st.st_mtime) >= before_refresh

    res_protected = cache_gc.prune_nix_cache(
        reuse_cache,
        max_age_days=30.0,
        max_bytes=0,
        grace_seconds=600.0,
        idle=False,
        dry_run=False,
        now=time.time() + 10.0,
    )
    assert res_protected["removedNars"] == 0, res_protected
    assert reused_nar.is_file()

    # Concurrent unlink between FileExistsError and utime must retry os.link cleanly.
    fd2, tmp_retry = state.create_staging_temp(reuse_cache / ".staging", "nar", 0o644)
    with os.fdopen(fd2, "wb") as handle:
        handle.write(b"payload-retried")
    orig_utime = os.utime
    unlinked_once = False

    def racing_utime(path, times=None, **kwargs):
        nonlocal unlinked_once
        if Path(path) == reused_nar and not unlinked_once:
            unlinked_once = True
            os.unlink(path)
        return orig_utime(path, times, **kwargs)

    os.utime = racing_utime
    try:
        retried = state.publish_immutable_file(
            tmp_retry, reused_nar, refresh_existing=True
        )
    finally:
        os.utime = orig_utime
    assert unlinked_once
    assert retried is True
    assert not tmp_retry.exists()
    assert reused_nar.read_bytes() == b"payload-retried"

    # Refuses to publish over a symlink destination.
    symlink_dest = reuse_cache / "nar" / "bad-link.nar.zst"
    os.symlink("/etc/passwd", symlink_dest)
    fd3, tmp_sym = state.create_staging_temp(reuse_cache / ".staging", "nar", 0o644)
    with os.fdopen(fd3, "wb") as handle:
        handle.write(b"x")
    try:
        state.publish_immutable_file(tmp_sym, symlink_dest, refresh_existing=True)
    except state.StateError:
        pass
    else:
        raise AssertionError("Expected StateError when destination is a symlink")
    assert not tmp_sym.exists()

    # 5. O(N) shared-NAR reference-counted quota eviction.
    quota_cache = mk_nix_cache("quota-shared-nar")
    nar_shared = quota_cache / "nar" / ("a" * 52 + ".nar.zst")
    nar_solo = quota_cache / "nar" / ("b" * 52 + ".nar.zst")
    nar_shared.write_bytes(b"s" * 1000)
    nar_solo.write_bytes(b"u" * 1000)

    def write_info(idx: str, nar_name: str, mtime: float) -> Path:
        h = idx * 32
        p = quota_cache / f"{h}.narinfo"
        p.write_text(
            f"StorePath: /nix/store/{h}-pkg\nURL: nar/{nar_name}\n", encoding="utf-8"
        )
        os.utime(p, (mtime, mtime))
        return p

    info_1 = write_info("1", nar_shared.name, real_now - 300.0)
    info_2 = write_info("2", nar_solo.name, real_now - 200.0)
    info_3 = write_info("3", nar_shared.name, real_now - 100.0)
    total_info_size = sum(p.stat().st_size for p in (info_1, info_2, info_3))
    max_bytes = 2000 + total_info_size - 10  # low_watermark ~= 1750

    res_quota = cache_gc.prune_nix_cache(
        quota_cache,
        max_age_days=0.0,
        max_bytes=max_bytes,
        grace_seconds=600.0,
        idle=True,
        dry_run=False,
        now=real_now,
    )
    assert res_quota["evictedNarinfos"] == 2, res_quota
    assert res_quota["survivingNarinfos"] == 1, res_quota
    assert res_quota["removedNars"] == 1, res_quota
    assert not info_1.exists()
    assert not info_2.exists()
    assert info_3.is_file()
    assert nar_shared.is_file()
    assert not nar_solo.exists()


def test_dry_run_accounting_locked_dirs_and_quota_reset(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    real_now = time.time()
    future_now = real_now + 45 * 86400.0
    recent_mtime = future_now - 2 * 86400.0

    # 1. Dry-run must not double-count expired files or falsely trigger quota reset.
    npm_under = work_dir / "npm-under"
    (npm_under / "_logs").mkdir(parents=True)
    (npm_under / "_cacache").mkdir(parents=True)
    (npm_under / "_logs" / "old.log").write_bytes(b"o" * 1000)
    fresh_blob = npm_under / "_cacache" / "blob"
    fresh_blob.write_bytes(b"f" * 400)
    os.utime(fresh_blob, (recent_mtime, recent_mtime))

    npm_under_dry = cache_gc.prune_npm_cache(
        npm_under,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    assert npm_under_dry["quotaReset"] is False, npm_under_dry
    assert npm_under_dry["reclaimedBytes"] == 1000, npm_under_dry

    gradle_under = work_dir / "gradle-under"
    (gradle_under / "daemon" / "8.10").mkdir(parents=True)
    (gradle_under / "caches").mkdir(parents=True)
    old_glog = gradle_under / "daemon" / "8.10" / "old.out.log"
    old_glog.write_bytes(b"o" * 1000)
    os.utime(old_glog, (real_now, real_now))
    fresh_jar = gradle_under / "caches" / "ok.jar"
    fresh_jar.write_bytes(b"f" * 400)
    os.utime(fresh_jar, (recent_mtime, recent_mtime))

    gradle_under_dry = cache_gc.prune_gradle_cache(
        gradle_under,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    assert gradle_under_dry["quotaReset"] is False, gradle_under_dry
    assert gradle_under_dry["reclaimedBytes"] == 1000, gradle_under_dry

    pip_under = work_dir / "pip-under"
    pip_under.mkdir(parents=True)
    (pip_under / "old.whl").write_bytes(b"o" * 1000)
    fresh_whl = pip_under / "new.whl"
    fresh_whl.write_bytes(b"f" * 400)
    os.utime(fresh_whl, (recent_mtime, recent_mtime))

    pip_under_dry = cache_gc.prune_idle_age_and_quota(
        pip_under,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    assert pip_under_dry["quotaReset"] is False, pip_under_dry
    assert pip_under_dry["reclaimedBytes"] == 1000, pip_under_dry

    # 2. When quota reset does trigger, dry-run and real reclaimedBytes match without double-counting.
    npm_over = work_dir / "npm-over"
    (npm_over / "_logs").mkdir(parents=True)
    (npm_over / "_cacache").mkdir(parents=True)
    (npm_over / "_logs" / "old.log").write_bytes(b"o" * 1000)
    npm_big = npm_over / "_cacache" / "big"
    npm_big.write_bytes(b"b" * 1200)
    os.utime(npm_big, (recent_mtime, recent_mtime))

    npm_over_dry = cache_gc.prune_npm_cache(
        npm_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    npm_over_real = cache_gc.prune_npm_cache(
        npm_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=False,
        now=future_now,
    )
    assert npm_over_dry["quotaReset"] is True, npm_over_dry
    assert npm_over_dry["reclaimedBytes"] == 2200, npm_over_dry
    assert npm_over_real["quotaReset"] is True, npm_over_real
    assert npm_over_real["reclaimedBytes"] == 2200, npm_over_real

    gradle_over = work_dir / "gradle-over"
    (gradle_over / "daemon" / "8.10").mkdir(parents=True)
    (gradle_over / "caches").mkdir(parents=True)
    glog_over = gradle_over / "daemon" / "8.10" / "old.out.log"
    glog_over.write_bytes(b"o" * 1000)
    os.utime(glog_over, (real_now, real_now))
    gjar_over = gradle_over / "caches" / "big.jar"
    gjar_over.write_bytes(b"b" * 1200)
    os.utime(gjar_over, (recent_mtime, recent_mtime))
    (gradle_over / "gradle.properties").write_text("user=1\n", encoding="utf-8")

    gradle_over_dry = cache_gc.prune_gradle_cache(
        gradle_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    gradle_over_real = cache_gc.prune_gradle_cache(
        gradle_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=False,
        now=future_now,
    )
    assert gradle_over_dry["quotaReset"] is True, gradle_over_dry
    assert gradle_over_dry["reclaimedBytes"] == 2200, gradle_over_dry
    assert gradle_over_real["quotaReset"] is True, gradle_over_real
    assert gradle_over_real["reclaimedBytes"] == 2200, gradle_over_real
    assert (gradle_over / "gradle.properties").is_file()

    pip_over = work_dir / "pip-over"
    pip_over.mkdir(parents=True)
    (pip_over / "old.whl").write_bytes(b"o" * 1000)
    pip_big = pip_over / "big.whl"
    pip_big.write_bytes(b"b" * 1200)
    os.utime(pip_big, (recent_mtime, recent_mtime))

    pip_over_dry = cache_gc.prune_idle_age_and_quota(
        pip_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=True,
        now=future_now,
    )
    pip_over_real = cache_gc.prune_idle_age_and_quota(
        pip_over,
        max_age_days=30.0,
        max_bytes=800,
        idle=True,
        dry_run=False,
        now=future_now,
    )
    assert pip_over_dry["quotaReset"] is True, pip_over_dry
    assert pip_over_dry["reclaimedBytes"] == 2200, pip_over_dry
    assert pip_over_real["quotaReset"] is True, pip_over_real
    assert pip_over_real["reclaimedBytes"] == 2200, pip_over_real

    # 3. Locked 0000 subdirs are untouched in dry-run and unlocked+reclaimed when not dry-run.
    locked_pip = work_dir / "locked-pip"
    locked_sub = locked_pip / "mode-0000"
    locked_sub.mkdir(parents=True)
    (locked_sub / "expired.whl").write_bytes(b"z" * 512)
    os.chmod(locked_sub, 0o000)
    try:
        cache_gc.prune_idle_age_and_quota(
            locked_pip,
            max_age_days=30.0,
            max_bytes=0,
            idle=True,
            dry_run=True,
            now=future_now,
        )
        assert stat.S_IMODE(os.lstat(locked_sub).st_mode) == 0

        res_unlock = cache_gc.prune_idle_age_and_quota(
            locked_pip,
            max_age_days=30.0,
            max_bytes=0,
            idle=True,
            dry_run=False,
            now=future_now,
        )
        assert res_unlock["reclaimedBytes"] == 512, res_unlock
        assert not locked_sub.exists()
    finally:
        if locked_sub.exists():
            os.chmod(locked_sub, 0o700)

    # Locked 0000 subdirs in cargo and gradle are also left untouched in dry-run and reclaimed in real run.
    locked_cargo = work_dir / "locked-cargo"
    locked_crate = locked_cargo / "registry" / "src" / "index-1" / "locked-0.1.0"
    locked_crate.mkdir(parents=True)
    (locked_crate / ".cargo-ok").write_text("", encoding="utf-8")
    (locked_crate / "lib.rs").write_bytes(b"c" * 512)
    os.utime(locked_crate / ".cargo-ok", (real_now, real_now))
    os.chmod(locked_crate, 0o000)

    locked_gradle = work_dir / "locked-gradle"
    locked_gcache = locked_gradle / "caches" / "locked-sub"
    locked_gcache.mkdir(parents=True)
    (locked_gcache / "artifact.jar").write_bytes(b"g" * 2048)
    os.chmod(locked_gcache, 0o000)
    try:
        cache_gc.prune_cargo_cache(
            locked_cargo,
            max_age_days=30.0,
            max_bytes=0,
            idle=True,
            dry_run=True,
            now=future_now,
        )
        cache_gc.prune_gradle_cache(
            locked_gradle,
            max_age_days=30.0,
            max_bytes=1024,
            idle=True,
            dry_run=True,
            now=future_now,
        )
        assert stat.S_IMODE(os.lstat(locked_crate).st_mode) == 0
        assert stat.S_IMODE(os.lstat(locked_gcache).st_mode) == 0

        cargo_unlock = cache_gc.prune_cargo_cache(
            locked_cargo,
            max_age_days=30.0,
            max_bytes=0,
            idle=True,
            dry_run=False,
            now=future_now,
        )
        gradle_unlock = cache_gc.prune_gradle_cache(
            locked_gradle,
            max_age_days=30.0,
            max_bytes=1024,
            idle=True,
            dry_run=False,
            now=future_now,
        )
        assert cargo_unlock["removedUnpackedTrees"] == 1, cargo_unlock
        assert not locked_crate.exists()
        assert gradle_unlock["quotaReset"] is True, gradle_unlock
        assert not locked_gcache.exists()
    finally:
        for path in (locked_crate, locked_gcache):
            if path.exists():
                os.chmod(path, 0o700)

    # Dry-run on an uninitialized Nix pool must not create .staging.
    nix_no_staging = work_dir / "nix-no-staging"
    nix_no_staging.mkdir()
    cache_gc.prune_nix_cache(
        nix_no_staging,
        max_age_days=30.0,
        max_bytes=0,
        grace_seconds=600.0,
        idle=False,
        dry_run=True,
        now=future_now,
    )
    assert not (nix_no_staging / ".staging").exists()

    # 4. Failed reset cleanup reports quotaReset=False.
    fail_pool = work_dir / "fail-reset"
    fail_pool.mkdir()
    stuck_file = fail_pool / "stuck.bin"
    stuck_file.write_bytes(b"s" * 2048)
    orig_unlink = os.unlink

    def failing_unlink(path, *args, **kwargs):
        if Path(path) == stuck_file:
            raise PermissionError("simulated undeletable entry")
        return orig_unlink(path, *args, **kwargs)

    os.unlink = failing_unlink
    try:
        fail_res = cache_gc.prune_idle_quota_reset(
            fail_pool, max_bytes=1024, idle=True, dry_run=False
        )
    finally:
        os.unlink = orig_unlink
    assert fail_res["quotaReset"] is False, fail_res
    assert stuck_file.is_file()


def test_cache_layout_schema_validation(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)

    def write_layout(name: str, payload: dict) -> Path:
        p = work_dir / f"{name}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    base_mount = {
        "id": "sample",
        "target": "/home/vscode/.cache/sample",
        "env": "SAMPLE_CACHE_DIR",
        "mode": "0700",
        "prune": {
            "strategy": "idle-age-and-quota",
            "maxBytes": 1024,
            "maxAgeDays": 0.5,
        },
    }
    valid_path = write_layout(
        "valid",
        {
            "mounts": [
                base_mount,
                {
                    "id": "manual-pool",
                    "target": "/var/cache/manual-pool",
                    "env": None,
                    "mode": "0755",
                    "prune": {"strategy": "manual", "maxBytes": None},
                },
            ]
        },
    )
    assert len(cache_gc.load_cache_layout(valid_path)) == 2

    invalid_cases: list[tuple[str, list[dict]]] = [
        ("outside-prefix", [{**base_mount, "target": "/tmp/sample"}]),
        ("bare-home-prefix", [{**base_mount, "target": "/home/vscode"}]),
        ("trailing-slash", [{**base_mount, "target": "/home/vscode/.cache/sample/"}]),
        ("double-slash", [{**base_mount, "target": "/home/vscode//.cache/sample"}]),
        ("dot-segment", [{**base_mount, "target": "/home/vscode/./sample"}]),
        ("dotdot-segment", [{**base_mount, "target": "/home/vscode/.cache/../sample"}]),
        (
            "duplicate-target",
            [base_mount, {**base_mount, "id": "sample-2"}],
        ),
        ("mode-missing-zero", [{**base_mount, "mode": "700"}]),
        ("mode-non-octal", [{**base_mount, "mode": "0800"}]),
        ("mode-int", [{**base_mount, "mode": 700}]),
        ("mode-missing", [{k: v for k, v in base_mount.items() if k != "mode"}]),
        ("env-empty", [{**base_mount, "env": ""}]),
        ("env-lowercase", [{**base_mount, "env": "sample_dir"}]),
        ("env-digit-prefix", [{**base_mount, "env": "1SAMPLE"}]),
        ("env-hyphen", [{**base_mount, "env": "SAMPLE-DIR"}]),
        ("env-bool", [{**base_mount, "env": True}]),
        (
            "maxbytes-bool",
            [{**base_mount, "prune": {**base_mount["prune"], "maxBytes": True}}],
        ),
        (
            "maxbytes-zero",
            [{**base_mount, "prune": {**base_mount["prune"], "maxBytes": 0}}],
        ),
        (
            "maxbytes-float",
            [{**base_mount, "prune": {**base_mount["prune"], "maxBytes": 12.5}}],
        ),
        (
            "maxage-bool",
            [{**base_mount, "prune": {**base_mount["prune"], "maxAgeDays": False}}],
        ),
        (
            "maxage-negative",
            [{**base_mount, "prune": {**base_mount["prune"], "maxAgeDays": -5}}],
        ),
    ]
    for case_name, mounts_payload in invalid_cases:
        bad_path = write_layout(f"bad-{case_name}", {"mounts": mounts_payload})
        try:
            cache_gc.load_cache_layout(bad_path)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for layout case {case_name!r}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime-lib",
        type=Path,
        required=True,
        help="Path to the built devcontainer-runtime-library directory",
    )
    parser.add_argument(
        "--post-build-hook",
        type=Path,
        required=True,
        help="Path to the built devcontainer-nix-post-build executable",
    )
    parser.add_argument(
        "--nix-bin",
        type=Path,
        required=True,
        help="Path to the nix CLI executable",
    )
    parser.add_argument(
        "--sample-store-path",
        type=Path,
        required=True,
        help="Path inside /nix/store used to exercise single-path binary cache publication",
    )
    args = parser.parse_args(argv)
    if not args.runtime_lib.is_dir():
        parser.error(f"--runtime-lib is not a directory: {args.runtime_lib}")
    for flag, path in (
        ("--post-build-hook", args.post_build_hook),
        ("--nix-bin", args.nix_bin),
    ):
        if not path.is_file() or not os.access(path, os.X_OK):
            parser.error(f"{flag} is not an executable file: {path}")
    if not args.sample_store_path.exists():
        parser.error(f"--sample-store-path does not exist: {args.sample_store_path}")
    return args


def main(argv: list[str] | None = None) -> int:
    global cache_gc, state
    args = parse_args(argv)
    sys.path.insert(0, str(args.runtime_lib.resolve()))
    import devcontainer_cache_gc as _cache_gc
    import devcontainer_state as _state

    cache_gc = _cache_gc
    state = _state
    with tempfile.TemporaryDirectory(prefix="devcontainers-runtime-cache-") as tmp:
        work_dir = Path(tmp)
        test_discovery_and_probes(work_dir / "discovery")
        test_concurrent_single_path_publish(
            work_dir / "publish",
            post_build_hook=args.post_build_hook.resolve(),
            nix_bin=args.nix_bin.resolve(),
            sample_store_path=args.sample_store_path,
        )
        test_post_build_large_drv_and_stderr_drain(
            work_dir / "post-build-safety",
            post_build_hook=args.post_build_hook.resolve(),
            sample_store_path=args.sample_store_path,
        )
        test_prune_caches_and_symlink_safety(work_dir / "gc")
        test_internal_symlinks_and_archive_mtime(work_dir / "symlinks-mtime")
        test_nix_gc_safety_nar_reuse_and_quota(work_dir / "nix-gc")
        test_dry_run_accounting_locked_dirs_and_quota_reset(work_dir / "dry-run-quota")
        test_cache_layout_schema_validation(work_dir / "schema")
    print("CHECK_RUNTIME_CACHE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
