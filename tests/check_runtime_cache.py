#!/usr/bin/env python3
"""Offline contract, concurrency, and symlink-isolation tests for runtime cache discovery, publishing, and pruning."""

from __future__ import annotations

import argparse
import http.server
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
cache_gc: Any = None
state: Any = None


@contextmanager
def serve_cache():
    files = {
        "/nix-cache-info": b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 30\n"
    }
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.command, self.path))
            body = files.get(self.path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

        def do_PUT(self):
            requests.append(("PUT", self.path))
            path = self.path.removeprefix("/upload")
            nar = path.startswith("/nar/")
            expected = "application/x-nix-nar" if nar else "text/x-nix-narinfo"
            if (
                not self.path.startswith("/upload/")
                or self.headers["Content-Type"] != expected
            ):
                self.send_error(400)
                return
            size = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(size)
            if not body or len(body) != size:
                self.send_error(411)
                return
            if not nar:
                fields = dict(
                    line.split(": ", 1) for line in body.decode().splitlines()
                )
                if "/" + fields["URL"] not in files or not fields["Sig"]:
                    self.send_error(409)
                    return
            self.send_response(409 if nar and path in files else 204)
            files[path] = body
            self.end_headers()

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"127.0.0.1:{server.server_port}", files, requests
        finally:
            server.shutdown()
            thread.join()


def generate_key(nix: Path, path: Path, name: str) -> str:
    with path.open("wb") as secret:
        subprocess.run(
            [nix, "key", "generate-secret", "--key-name", name],
            stdout=secret,
            check=True,
        )
    path.chmod(0o400)
    with path.open("rb") as secret:
        return subprocess.check_output(
            [nix, "key", "convert-secret-to-public"], stdin=secret, text=True
        ).strip()


def test_init_readiness(work_dir: Path) -> None:
    work_dir.mkdir(parents=True)
    environ = {"XDG_STATE_HOME": str(work_dir / "state")}
    ready = work_dir / "state/devcontainer/.init.ready"
    cmdline = work_dir / "cmdline"
    pid_stat = work_dir / "stat"
    cmdline.write_bytes(b"/usr/bin/devcontainer-entrypoint\x00/bin/bash\x00")
    prefix = "1 (devcontainer (init)) S " + "0 " * 18
    pid_stat.write_text(prefix + "12345 0\n", encoding="ascii")
    started = threading.Event()
    finished = threading.Event()

    def wait_for_ready(timeout: float = 5.0) -> None:
        started.set()
        state.wait_for_init_ready(
            environ,
            pid1_cmdline_path=cmdline,
            pid1_stat_path=pid_stat,
            timeout=timeout,
        )
        finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        # Even a matching token cannot let a reader past the exclusive lock.
        with state.init_lock(environ, exclusive=True):
            waiter = pool.submit(wait_for_ready)
            assert started.wait(timeout=5)
            state.mark_init_ready(environ, pid1_stat_path=pid_stat)
            assert ready.read_bytes() == b"12345\n"
            assert not finished.wait(timeout=0.1)
        waiter.result(timeout=5)

        # A new PID 1 has started but has not acquired the lock yet.
        pid_stat.write_text(prefix + "67890 0\n", encoding="ascii")
        started.clear()
        finished.clear()
        waiter = pool.submit(wait_for_ready)
        assert started.wait(timeout=5)
        assert not finished.wait(timeout=0.1)
        with state.init_lock(environ, exclusive=True):
            state.mark_init_ready(environ, pid1_stat_path=pid_stat)
            assert ready.read_bytes() == b"67890\n"
        waiter.result(timeout=5)

        with state.init_lock(environ):
            waiter = pool.submit(wait_for_ready, 0.01)
            assert isinstance(waiter.exception(timeout=5), state.StateError)

    ready.unlink()
    try:
        wait_for_ready(timeout=0.01)
    except state.StateError as exc:
        assert (
            str(exc) == "timed out waiting for devcontainer-entrypoint initialization"
        )
    else:
        raise AssertionError("Missing readiness marker must time out during startup")

    cmdline.write_bytes(b"/sbin/tini\x00")
    wait_for_ready(timeout=0.0)


def test_discovery_and_probes(work_dir: Path, nix: Path) -> None:
    work_dir.mkdir()
    conf = work_dir / "devcontainer/nix-local-cache.conf"
    hook = "/nix/store/mock-hook/bin/devcontainer-nix-post-build"
    key = work_dir / "upload.key"
    pub = generate_key(nix, key, "devcontainer-local-1")
    link = work_dir / "symlink.key"
    link.symlink_to(key)
    invalid = work_dir / "invalid.key"
    invalid.write_text("invalid:AAAA")
    unreadable = work_dir / "unreadable.key"
    unreadable.write_bytes(key.read_bytes())
    unreadable.chmod(0)

    def refresh(env, *expected, upload_key=key, online=True):
        active = state.refresh_local_cache(
            {"XDG_STATE_HOME": str(work_dir), **env},
            post_build_hook=hook,
            upload_key_path=upload_key,
            has_external_net=online,
        )
        assert active == bool(expected), env
        if active:
            assert conf.read_text().splitlines() == [*expected, "fallback = true"], (
                conf.read_text()
            )
        else:
            assert not conf.exists()

    with (
        serve_cache() as (host, host_files, _),
        serve_cache() as (shared, shared_files, _),
    ):
        host_env = {"DEVCONTAINER_HOST_STORE_CACHE_ADDR": host}
        shared_env = {
            "DEVCONTAINER_SHARED_CACHE_ADDR": shared,
            "DEVCONTAINER_SHARED_CACHE_PUBKEY": pub,
        }
        host_url = f"http://{host}?trusted=1&priority=20"
        shared_url = f"http://{shared}?priority=30"
        trust = f"extra-trusted-public-keys = {pub}"
        enable = f"post-build-hook = {hook}"

        refresh({})
        for bad_pub in ("", "invalid:AAAA"):
            try:
                refresh({**shared_env, "DEVCONTAINER_SHARED_CACHE_PUBKEY": bad_pub})
            except state.StateError:
                pass
            else:
                raise AssertionError("Shared cache requires a valid public key")

        refresh(host_env, f"extra-substituters = {host_url}")
        bad_keys = [link, invalid, work_dir / "missing.key"]
        if os.geteuid() != 0:
            bad_keys.append(unreadable)
        for bad_key in bad_keys:
            refresh(
                shared_env,
                f"extra-substituters = {shared_url}",
                trust,
                upload_key=bad_key,
            )
        refresh(shared_env, f"substituters = {shared_url}", trust, enable, online=False)
        both = host_env | shared_env
        refresh(both, f"extra-substituters = {host_url} {shared_url}", trust, enable)
        refresh({})

        host_files["/nix-cache-info"] = b"<html>not a nix cache</html>"
        refresh(both, f"extra-substituters = {shared_url}", trust, enable)
        del shared_files["/nix-cache-info"]
        refresh(both)


def test_concurrent_single_path_publish(
    work_dir: Path, post_build_hook: Path, nix: Path, sample_store_path: Path
) -> None:
    work_dir.mkdir()
    store_path = str(sample_store_path.resolve())
    narinfo_path = "/" + sample_store_path.name.split("-", 1)[0] + ".narinfo"
    key = work_dir / "upload.key"
    other_key = work_dir / "other.key"
    pub = generate_key(nix, key, "devcontainer-local-1")
    other_pub = generate_key(nix, other_key, "other-key-1")
    link = work_dir / "symlink.key"
    link.symlink_to(key)

    def publish(drv=None, upload_key=key, **settings):
        env = os.environ | {
            "DEVCONTAINER_NIX_CACHE_DEBUG": "1",
            "DEVCONTAINER_SHARED_CACHE_ADDR": addr,
            "OUT_PATHS": store_path,
            **settings,
        }
        if drv is None:
            env.pop("DRV_PATH", None)
        else:
            env["DRV_PATH"] = str(drv)
        result = subprocess.run(
            [post_build_hook, "--upload-key", upload_key],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0 and not result.stderr, result

    with serve_cache() as (addr, files, requests):
        # Keep generated derivations in a private store.
        local = {
            "NIX_STORE_DIR": str(work_dir / "store"),
            "NIX_STATE_DIR": str(work_dir / "state"),
        }
        for structured in ("false", "true"):
            expr = (
                '(derivation { name = "local-only"; system = "x86_64-linux"; '
                f'builder = "/bin/sh"; __structuredAttrs = {structured}; allowSubstitutes = false; }}).drvPath'
            )
            drv = subprocess.check_output(
                [nix, "eval", "--raw", "--expr", expr],
                env=os.environ | local,
                text=True,
            )
            publish(drv, **local)
        publish(upload_key=link)
        assert requests == [], requests

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(publish, [None] * 8))
        info = dict(
            line.split(": ", 1) for line in files[narinfo_path].decode().splitlines()
        )
        nar = "/" + info["URL"]
        assert set(files) == {"/nix-cache-info", narinfo_path, nar}, files.keys()
        assert info["StorePath"] == store_path and info["Compression"] == "zstd"
        assert nar == f"/nar/{info['FileHash'].removeprefix('sha256:')}.nar.zst"
        assert int(info["FileSize"]) == len(files[nar]) > 0
        assert info["Sig"].startswith("devcontainer-local-1:")

        # A local signature permits a retry. HEAD avoids redundant uploads.
        requests.clear()
        publish(work_dir / "missing.drv")
        assert requests == [("HEAD", narinfo_path)], requests
        del files[narinfo_path]
        publish()  # Existing NAR returns 409, metadata must still be published.
        assert narinfo_path in files

        # A signature from another cache must skip even the HEAD request.
        requests.clear()
        publish(upload_key=other_key)
        assert requests == [], requests

        for public_key, expected in ((pub, 0), (other_pub, 2)):
            result = subprocess.run(
                [
                    nix,
                    "store",
                    "verify",
                    "--store",
                    f"http://{addr}",
                    "--sigs-needed",
                    "1",
                    "--trusted-public-keys",
                    public_key,
                    store_path,
                ],
                capture_output=True,
                text=True,
                check=False,
                env=os.environ | {"XDG_CACHE_HOME": str(work_dir / "client-cache")},
            )
            assert result.returncode == expected, result.stderr


def test_uv_cache_requires_idle(work_dir: Path) -> None:
    uv_dir = work_dir / "cache"
    uv_dir.mkdir(parents=True)
    entry = uv_dir / "artifact"
    entry.write_bytes(b"cached")
    uv = work_dir / "uv"
    args = work_dir / "uv.args"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "Path(__file__).with_suffix('.args').write_text('\\n'.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    online = cache_gc.prune_uv_cache(
        uv_dir, max_bytes=1, idle=False, dry_run=False, uv_bin=str(uv)
    )
    assert online["skipped"] == "active_containers", online
    assert online["reclaimedBytes"] == 0, online
    assert not args.exists()
    assert entry.read_bytes() == b"cached"

    idle = cache_gc.prune_uv_cache(
        uv_dir, max_bytes=1, idle=True, dry_run=False, uv_bin=str(uv)
    )
    assert idle["uvPruneExecuted"] is True, idle
    assert args.read_text(encoding="utf-8").splitlines() == [
        "cache",
        "prune",
        "--ci",
        "--no-config",
        "--offline",
        "--quiet",
        "--cache-dir",
        str(uv_dir),
    ]
    assert idle["quotaReset"] is True, idle
    assert not entry.exists()


def test_online_npm_grace(work_dir: Path) -> None:
    npm_dir = work_dir / "npm"
    logs = npm_dir / "_logs"
    logs.mkdir(parents=True)
    recent = logs / "recent.log"
    stale = logs / "stale.log"
    recent.write_bytes(b"recent")
    stale.write_bytes(b"stale")
    blob = npm_dir / "_cacache" / "blob"
    blob.parent.mkdir()
    blob.write_bytes(b"over quota")

    # GC considers both ctime and mtime, so advance the clock past stale's ctime.
    now = time.time() + 1200.0
    os.utime(recent, (now - 60.0, now - 60.0))
    online = cache_gc.prune_npm_cache(
        npm_dir,
        max_age_days=0.0,
        grace_seconds=600.0,
        max_bytes=1,
        idle=False,
        dry_run=False,
        now=now,
    )
    assert online["quotaReset"] is False, online
    assert online["reclaimedBytes"] == len(b"stale"), online
    assert not stale.exists()
    assert recent.read_bytes() == b"recent"
    assert blob.read_bytes() == b"over quota"

    # A non-default grace period must reach npm through the pool dispatcher.
    layout_path = REPO_ROOT / "data/cache-layout.json"
    mounts = cache_gc.load_cache_layout(layout_path)
    summary = cache_gc.run_prune(
        cache_layout_path=layout_path,
        target_overrides={item["id"]: work_dir / item["id"] for item in mounts},
        max_age_days=0.0,
        grace_seconds=30.0,
        pool_max_bytes=1,
        idle=False,
        now=now,
    )
    assert summary["pools"]["npm"]["reclaimedBytes"] == len(b"recent"), summary
    assert not recent.exists()
    assert blob.read_bytes() == b"over quota"


def test_prune_caches_and_symlink_safety(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    layout_path = REPO_ROOT / "data" / "cache-layout.json"
    mounts = cache_gc.load_cache_layout(layout_path)
    assert cache_gc.load_cache_layout() == mounts
    assert len(mounts) == 19, len(mounts)
    assert all(item["id"] != "nix" for item in mounts), mounts

    # Removed --nix-max-bytes CLI flag must be rejected.
    try:
        cache_gc.build_parser().parse_args(["--nix-max-bytes", "1024"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("Expected --nix-max-bytes to be rejected")

    sentinel_dir = work_dir / "host-sentinel"
    sentinel_dir.mkdir(parents=True, exist_ok=True)
    sentinel_file = sentinel_dir / "secret.key"
    sentinel_file.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
    os.chmod(sentinel_file, 0o600)

    pools_root = work_dir / "pools"
    overrides = {item["id"]: pools_root / item["id"] for item in mounts}

    real_now = time.time()
    now = real_now + 45 * 86400.0
    old_mtime = now - 45 * 86400.0
    recent_mtime = now - 2 * 86400.0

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

    def prune(*, idle: bool, dry_run: bool = False):
        return cache_gc.run_prune(
            cache_layout_path=layout_path,
            target_overrides=overrides,
            max_age_days=30.0,
            pool_max_bytes=1024,
            grace_seconds=600.0,
            idle=idle,
            dry_run=dry_run,
            now=now + 602.0 if idle else now,
            uv_bin=None,
        )

    # Online mode leaves idle-only pools and manual chromium-git untouched.
    online_res = prune(idle=False)
    assert "nix" not in online_res["pools"]
    assert old_crate_src.exists()
    assert gomod_ro.exists()
    assert pip_old.exists()
    assert gradle_old_log.exists()
    assert chromium_pack.exists()
    assert online_res["pools"]["chromium-git"]["sizeBytes"] == 16384

    try:
        prune(idle=True, dry_run=True)
        assert stat.S_IMODE(os.lstat(gobuild_locked).st_mode) == 0
        idle_res = prune(idle=True)
    finally:
        if gobuild_locked.exists():
            os.chmod(gobuild_locked, 0o700)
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


def test_dry_run_accounting_locked_dirs_and_quota_reset(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    real_now = time.time()
    future_now = real_now + 45 * 86400.0
    recent_mtime = future_now - 2 * 86400.0

    # Age reclamation counts once, whether or not the remainder exceeds quota.
    for name, prune, old, new in (
        ("npm", cache_gc.prune_npm_cache, "_logs/old.log", "_cacache/blob"),
        (
            "gradle",
            cache_gc.prune_gradle_cache,
            "daemon/8.10/old.out.log",
            "caches/ok.jar",
        ),
        ("pip", cache_gc.prune_idle_age_and_quota, "old.whl", "new.whl"),
    ):
        for size, reset, reclaimed in ((400, False, 1000), (1200, True, 2200)):
            pool = work_dir / f"{name}-{size}"
            expired, fresh = pool / old, pool / new
            expired.parent.mkdir(parents=True)
            fresh.parent.mkdir(parents=True, exist_ok=True)
            expired.write_bytes(b"o" * 1000)
            fresh.write_bytes(b"f" * size)
            os.utime(fresh, (recent_mtime, recent_mtime))
            if name == "gradle":
                (pool / "gradle.properties").write_text("user=1\n")

            for dry_run in (True, False):
                result = prune(
                    pool,
                    max_age_days=30.0,
                    max_bytes=800,
                    idle=True,
                    dry_run=dry_run,
                    now=future_now,
                )
                assert result["quotaReset"] is reset, (pool, result)
                assert result["reclaimedBytes"] == reclaimed, (pool, result)
                assert expired.exists() == dry_run
                assert fresh.exists() == (dry_run or not reset)
                if name == "gradle":
                    assert (pool / "gradle.properties").is_file()

    # Locked 0000 subdirs are untouched in dry-run and unlocked+reclaimed when not dry-run.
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

    # Failed reset cleanup reports quotaReset=False.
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
        test_init_readiness(work_dir / "init")
        test_discovery_and_probes(work_dir / "discovery", args.nix_bin)
        test_concurrent_single_path_publish(
            work_dir / "publish",
            args.post_build_hook,
            args.nix_bin,
            args.sample_store_path,
        )
        test_uv_cache_requires_idle(work_dir / "uv")
        test_online_npm_grace(work_dir / "npm")
        test_prune_caches_and_symlink_safety(work_dir / "gc")
        test_internal_symlinks_and_archive_mtime(work_dir / "symlinks-mtime")
        test_dry_run_accounting_locked_dirs_and_quota_reset(work_dir / "dry-run-quota")
    print("CHECK_RUNTIME_CACHE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
