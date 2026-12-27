#!/usr/bin/env python3
"""Offline contract, concurrency, and symlink-isolation tests for runtime cache discovery, publishing, and pruning."""

from __future__ import annotations

import argparse
import base64
import hashlib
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


class _MockNcpsServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls) -> None:
        super().__init__(server_address, handler_cls)
        self.lock = threading.Lock()
        self.nars: dict[str, bytes] = {}
        self.narinfos: dict[str, bytes] = {}
        self.violations: list[str] = []
        self.head_narinfo_count = 0
        self.put_nar_count = 0
        self.put_narinfo_count = 0


class _MockNcpsHandler(http.server.BaseHTTPRequestHandler):
    server: _MockNcpsServer

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        payload: bytes,
        *,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head_only and payload:
            self.wfile.write(payload)

    def _handle_read(self, *, head_only: bool) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/nix-cache-info":
            info = b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 30\n"
            self._send_bytes(200, "text/x-nix-cache-info", info, head_only=head_only)
            return
        if path.startswith("/") and "/" not in path[1:] and path.endswith(".narinfo"):
            name = path[1:]
            with self.server.lock:
                if head_only:
                    self.server.head_narinfo_count += 1
                payload = self.server.narinfos.get(name)
            if payload is None:
                self._send_bytes(404, "text/plain", b"", head_only=head_only)
            else:
                self._send_bytes(
                    200, "text/x-nix-narinfo", payload, head_only=head_only
                )
            return
        if path.startswith("/nar/") and "/" not in path.removeprefix("/nar/"):
            nar_name = path.removeprefix("/nar/")
            with self.server.lock:
                payload = self.server.nars.get(nar_name)
            if payload is None:
                self._send_bytes(404, "text/plain", b"", head_only=head_only)
            else:
                self._send_bytes(
                    200, "application/x-nix-nar", payload, head_only=head_only
                )
            return
        self._send_bytes(404, "text/plain", b"", head_only=head_only)

    def do_HEAD(self) -> None:
        self._handle_read(head_only=True)

    def do_GET(self) -> None:
        self._handle_read(head_only=False)

    def do_PUT(self) -> None:
        path = self.path.split("?", 1)[0]
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.isdigit():
            with self.server.lock:
                self.server.violations.append(
                    f"missing Content-Length on PUT {path}: {raw_len!r}"
                )
            self._send_bytes(411, "text/plain", b"Length Required\n")
            return
        body = self.rfile.read(int(raw_len, 10))

        if path.startswith("/upload/nar/") and "/" not in path.removeprefix(
            "/upload/nar/"
        ):
            nar_name = path.removeprefix("/upload/nar/")
            ctype = self.headers.get("Content-Type", "")
            with self.server.lock:
                if ctype != "application/x-nix-nar":
                    self.server.violations.append(
                        f"unexpected NAR Content-Type {ctype!r} on {path}"
                    )
                if not body:
                    self.server.violations.append(f"empty NAR upload on {path}")
                self.server.nars[nar_name] = body
                self.server.put_nar_count += 1
            self._send_bytes(204, "text/plain", b"")
            return

        if (
            path.startswith("/upload/")
            and "/" not in path.removeprefix("/upload/")
            and path.endswith(".narinfo")
        ):
            info_name = path.removeprefix("/upload/")
            ctype = self.headers.get("Content-Type", "")
            text = body.decode("utf-8", errors="replace")
            url_nar_name = ""
            sig_value = ""
            for line in text.splitlines():
                if line.startswith("URL:"):
                    raw_url = line.split(":", 1)[1].strip()
                    if raw_url.startswith("nar/"):
                        url_nar_name = raw_url.removeprefix("nar/")
                elif line.startswith("Sig:"):
                    sig_value = line.split(":", 1)[1].strip()

            with self.server.lock:
                if ctype != "text/x-nix-narinfo":
                    self.server.violations.append(
                        f"unexpected narinfo Content-Type {ctype!r} on {path}"
                    )
                if not url_nar_name or url_nar_name not in self.server.nars:
                    self.server.violations.append(
                        f"narinfo {info_name} uploaded before NAR {url_nar_name!r}"
                    )
                    self._send_bytes(409, "text/plain", b"missing NAR\n")
                    return
                if not sig_value:
                    self.server.violations.append(
                        f"narinfo {info_name} missing Sig header"
                    )
                    self._send_bytes(400, "text/plain", b"missing Sig\n")
                    return
                self.server.narinfos[info_name] = body
                self.server.put_narinfo_count += 1
            self._send_bytes(204, "text/plain", b"")
            return

        self._send_bytes(404, "text/plain", b"")

    def log_message(self, format: str, *args) -> None:
        return


def _serve_mock_ncps() -> tuple[_MockNcpsServer, str]:
    server = _MockNcpsServer(("127.0.0.1", 0), _MockNcpsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"127.0.0.1:{port}"


def _derive_test_keypair(label: bytes, key_name: str) -> tuple[str, str]:
    seed = hashlib.sha256(label).digest()
    pub = state.ed25519_public_key(seed)
    pub_str = f"{key_name}:{base64.b64encode(pub).decode('ascii')}"
    sec_str = f"{key_name}:{base64.b64encode(seed + pub).decode('ascii')}"
    return pub_str, sec_str


def _run_post_build_worker(args: tuple[str, str, str, str, str]) -> int:
    post_build_hook, cache_addr, key_file, out_path, drv_path = args
    env = dict(os.environ)
    env["DEVCONTAINER_NIX_CACHE_DEBUG"] = "1"
    env["DEVCONTAINER_SHARED_CACHE_ADDR"] = cache_addr
    env["OUT_PATHS"] = out_path
    if drv_path:
        env["DRV_PATH"] = drv_path
    else:
        env.pop("DRV_PATH", None)
    cmd = [post_build_hook]
    if key_file:
        cmd.extend(["--upload-key", key_file])
    res = subprocess.run(
        cmd,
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


def test_discovery_and_probes(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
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

    pub_key, sec_key = _derive_test_keypair(
        b"devcontainer-discovery-fixture-v1", "devcontainer-local-1"
    )
    key_name, seed, pub = state.parse_nix_secret_key(sec_key)
    assert key_name == "devcontainer-local-1"
    assert state.parse_nix_public_key(pub_key) == pub_key

    # Corrupting the public half of a 64-byte secret key must fail validation.
    bad_pub = bytes([pub[0] ^ 0x01]) + pub[1:]
    bad_sec_key = (
        f"devcontainer-local-1:{base64.b64encode(seed + bad_pub).decode('ascii')}"
    )
    for invalid_sec in ("", "no-colon", "k:AAAA", bad_sec_key):
        try:
            state.parse_nix_secret_key(invalid_sec)
        except state.StateError:
            pass
        else:
            raise AssertionError(
                f"Expected StateError for invalid secret key {invalid_sec!r}"
            )

    valid_key_file = work_dir / "upload.key"
    valid_key_file.write_text(sec_key + "\n", encoding="utf-8")
    os.chmod(valid_key_file, 0o400)

    missing_key_file = work_dir / "missing-upload.key"
    symlink_key_file = work_dir / "symlink-upload.key"
    os.symlink(valid_key_file, symlink_key_file)
    invalid_key_file = work_dir / "invalid-upload.key"
    invalid_key_file.write_text(bad_sec_key + "\n", encoding="utf-8")
    unreadable_key_file = work_dir / "unreadable-upload.key"
    unreadable_key_file.write_text(sec_key + "\n", encoding="utf-8")
    os.chmod(unreadable_key_file, 0o000)

    fake_srv, fake_addr = _serve_http(b"<html>not a nix cache</html>\n")
    host_srv, host_addr = _serve_http(
        b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 20\n"
    )
    shared_srv, shared_addr = _serve_http(
        b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 30\n"
    )
    try:
        # 1. No explicit host endpoints -> no config file written.
        assert not state.refresh_local_cache(
            base_env,
            mounts=set(),
            post_build_hook=hook_path,
            upload_key_path=valid_key_file,
        )
        assert not conf_file.exists()

        # 2. Missing or malformed DEVCONTAINER_SHARED_CACHE_PUBKEY raises StateError.
        for bad_pub_val in (
            "",
            "   ",
            "missing-colon",
            "bad name:R5qKwREJQgkNP38RhFlfDYev7KYt/Aak+pGyyGolQwQ=",
            "devcontainer-local-1:short=",
            "devcontainer-local-1:R5qKwREJQgkNP38RhFlfDYev7KYt/Aak+pGyyGolQwR=",
        ):
            bad_env = {
                **base_env,
                "DEVCONTAINER_SHARED_CACHE_ADDR": shared_addr,
                "DEVCONTAINER_SHARED_CACHE_PUBKEY": bad_pub_val,
            }
            try:
                state.refresh_local_cache(
                    bad_env,
                    post_build_hook=hook_path,
                    upload_key_path=valid_key_file,
                )
            except state.StateError:
                pass
            else:
                raise AssertionError(
                    f"Expected StateError for DEVCONTAINER_SHARED_CACHE_PUBKEY={bad_pub_val!r}"
                )

        # 3. Non-Nix HTTP servers on either opt-in variable are ignored and remove stale config.
        assert not state.refresh_local_cache(
            {
                **base_env,
                "DEVCONTAINER_HOST_STORE_CACHE_ADDR": fake_addr,
                "DEVCONTAINER_SHARED_CACHE_ADDR": fake_addr,
                "DEVCONTAINER_SHARED_CACHE_PUBKEY": pub_key,
            },
            post_build_hook=hook_path,
            upload_key_path=valid_key_file,
        )
        assert not conf_file.exists()

        # 4. Host store cache alone enables trusted=1&priority=20 without upload hook.
        assert state.refresh_local_cache(
            {
                **base_env,
                "DEVCONTAINER_HOST_STORE_CACHE_ADDR": host_addr,
            },
            post_build_hook=hook_path,
            has_external_net=True,
            upload_key_path=valid_key_file,
        )
        assert_cache_config(
            f"extra-substituters = http://{host_addr}?trusted=1&priority=20",
            "fallback = true",
        )

        # 5. Shared ncps cache uses ?priority=30 (NO trusted=1), adds extra-trusted-public-keys,
        # and gates post-build-hook strictly on a readable plain valid 64-byte upload key.
        shared_env = {
            **base_env,
            "DEVCONTAINER_SHARED_CACHE_ADDR": shared_addr,
            "DEVCONTAINER_SHARED_CACHE_PUBKEY": pub_key,
        }
        candidate_bad_keys = [missing_key_file, symlink_key_file, invalid_key_file]
        if os.geteuid() != 0:
            candidate_bad_keys.append(unreadable_key_file)
        for bad_key_path in candidate_bad_keys:
            assert state.refresh_local_cache(
                shared_env,
                post_build_hook=hook_path,
                has_external_net=True,
                upload_key_path=bad_key_path,
            )
            assert_cache_config(
                f"extra-substituters = http://{shared_addr}?priority=30",
                f"extra-trusted-public-keys = {pub_key}",
                "fallback = true",
            )
            assert "trusted=1" not in conf_file.read_text(encoding="utf-8")

        # Valid upload key wires post-build-hook; has_external_net=False overrides
        # substituters= so offline bridge containers never stall on public endpoints.
        assert state.refresh_local_cache(
            shared_env,
            post_build_hook=hook_path,
            has_external_net=False,
            upload_key_path=valid_key_file,
        )
        assert_cache_config(
            f"substituters = http://{shared_addr}?priority=30",
            f"extra-trusted-public-keys = {pub_key}",
            f"post-build-hook = {hook_path}",
            "fallback = true",
        )

        # 6. Both host store cache and shared ncps cache reachable concurrently.
        assert state.refresh_local_cache(
            {
                **shared_env,
                "DEVCONTAINER_HOST_STORE_CACHE_ADDR": host_addr,
            },
            post_build_hook=hook_path,
            has_external_net=True,
            upload_key_path=valid_key_file,
        )
        assert_cache_config(
            f"extra-substituters = http://{host_addr}?trusted=1&priority=20 http://{shared_addr}?priority=30",
            f"extra-trusted-public-keys = {pub_key}",
            f"post-build-hook = {hook_path}",
            "fallback = true",
        )

        # 7. Subsequent refresh with no endpoints unlinks nix-local-cache.conf.
        assert not state.refresh_local_cache(base_env, post_build_hook=hook_path)
        assert not conf_file.exists()
    finally:
        os.chmod(unreadable_key_file, 0o600)
        fake_srv.shutdown()
        host_srv.shutdown()
        shared_srv.shutdown()


def test_concurrent_single_path_publish(
    work_dir: Path,
    *,
    post_build_hook: Path,
    nix_bin: Path,
    sample_store_path: Path,
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    resolved_sample = sample_store_path.resolve()
    assert str(resolved_sample).startswith("/nix/store/"), resolved_sample
    store_root = "/" + "/".join(resolved_sample.parts[1:4])
    store_hash = Path(store_root).name.split("-", 1)[0]

    pub_key, sec_key = _derive_test_keypair(
        b"devcontainer-ncps-publish-test-v1", "devcontainer-local-1"
    )
    other_pub_key, _ = _derive_test_keypair(
        b"devcontainer-ncps-untrusted-key-v1", "other-key-1"
    )

    key_file = work_dir / "upload.key"
    key_file.write_text(sec_key + "\n", encoding="utf-8")
    os.chmod(key_file, 0o400)

    symlink_key = work_dir / "symlink.key"
    os.symlink(key_file, symlink_key)

    hook_str = str(post_build_hook)
    ncps_srv, ncps_addr = _serve_mock_ncps()
    try:
        # 1. Filtering check: allowSubstitutes = false derivation and symlink key must be skipped.
        no_subst_drv = work_dir / "local-only.drv"
        no_subst_drv.write_text(
            'Derive([("out","/nix/store/00000000000000000000000000000000-x","","")],[],[],'
            '"x86_64-linux","/bin/sh",[],[("allowSubstitutes",""),("name","x")])',
            encoding="utf-8",
        )
        _run_post_build_worker(
            (hook_str, ncps_addr, str(key_file), store_root, str(no_subst_drv))
        )
        _run_post_build_worker((hook_str, ncps_addr, str(symlink_key), store_root, ""))
        assert ncps_srv.narinfos == {}
        assert ncps_srv.nars == {}

        # 2. 8 concurrent workers publishing a real /nix/store path to the mock ncps server.
        tasks = [(hook_str, ncps_addr, str(key_file), store_root, "") for _ in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_run_post_build_worker, tasks))
        assert all(code == 0 for code in results), results
        assert ncps_srv.violations == [], ncps_srv.violations
        assert list(ncps_srv.narinfos.keys()) == [f"{store_hash}.narinfo"]
        assert len(ncps_srv.nars) == 1

        # 3. HEAD 200 deduplication: already-present .narinfo skips compressing & uploading.
        with ncps_srv.lock:
            before_heads = ncps_srv.head_narinfo_count
            ncps_srv.put_nar_count = 0
            ncps_srv.put_narinfo_count = 0
        _run_post_build_worker((hook_str, ncps_addr, str(key_file), store_root, ""))
        with ncps_srv.lock:
            assert ncps_srv.head_narinfo_count == before_heads + 1
            assert ncps_srv.put_nar_count == 0
            assert ncps_srv.put_narinfo_count == 0

        # 4. Verify Nix itself parses and cryptographically verifies our Ed25519 signature + zstd NAR.
        xdg_cache = work_dir / "nix-client-cache"
        xdg_cache.mkdir(parents=True, exist_ok=True)
        verify_env = os.environ | {"XDG_CACHE_HOME": str(xdg_cache)}

        info_out = subprocess.check_output(
            [
                str(nix_bin),
                "--extra-experimental-features",
                "nix-command",
                "path-info",
                "--store",
                f"http://{ncps_addr}",
                "--json",
                "--json-format",
                "1",
                store_root,
            ],
            env=verify_env,
            text=True,
            stderr=subprocess.PIPE,
        )
        parsed = json.loads(info_out)
        assert store_root in parsed, parsed
        assert parsed[store_root]["narSize"] > 0
        assert any(
            sig.startswith("devcontainer-local-1:")
            for sig in parsed[store_root].get("signatures", [])
        ), parsed

        verify_ok = subprocess.run(
            [
                str(nix_bin),
                "--extra-experimental-features",
                "nix-command",
                "store",
                "verify",
                "--store",
                f"http://{ncps_addr}",
                "--sigs-needed",
                "1",
                "--trusted-public-keys",
                pub_key,
                store_root,
            ],
            env=verify_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_ok.returncode == 0, (
            f"nix store verify failed ({verify_ok.returncode}): {verify_ok.stderr}"
        )

        # Negative control: wrong public key must fail verification with exit code 2 (untrusted).
        verify_untrusted = subprocess.run(
            [
                str(nix_bin),
                "--extra-experimental-features",
                "nix-command",
                "store",
                "verify",
                "--store",
                f"http://{ncps_addr}",
                "--sigs-needed",
                "1",
                "--trusted-public-keys",
                other_pub_key,
                store_root,
            ],
            env=verify_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_untrusted.returncode == 2, (
            verify_untrusted.returncode,
            verify_untrusted.stderr,
        )
    finally:
        ncps_srv.shutdown()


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

    _, sec_key = _derive_test_keypair(
        b"devcontainer-post-build-safety-v1", "devcontainer-local-1"
    )
    key_file = work_dir / "upload.key"
    key_file.write_text(sec_key + "\n", encoding="utf-8")
    os.chmod(key_file, 0o400)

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

    # End-to-end hook skips publishing when a >512 KiB .drv disables substitutes at the end,
    # and skips paths that already carry an upstream cache signature.
    ncps_srv, ncps_addr = _serve_mock_ncps()
    try:
        _run_post_build_worker(
            (
                str(post_build_hook),
                ncps_addr,
                str(key_file),
                store_root,
                str(large_no_subst_drv),
            )
        )
        assert f"{store_hash}.narinfo" not in ncps_srv.narinfos

        orig_query = post_build.query_path_info
        post_build.query_path_info = lambda paths, env: {
            store_root: {
                "narHash": "sha256-" + base64.b64encode(b"\x11" * 32).decode("ascii"),
                "narSize": 128,
                "references": [],
                "signatures": ["cache.nixos.org-1:AAAA"],
            }
        }
        try:
            rc = post_build.publish_outputs(
                {
                    "OUT_PATHS": store_root,
                    "DEVCONTAINER_SHARED_CACHE_ADDR": ncps_addr,
                },
                upload_key_override=key_file,
            )
            assert rc == 0
            assert ncps_srv.head_narinfo_count == 0
            assert ncps_srv.narinfos == {}
        finally:
            post_build.query_path_info = orig_query
    finally:
        ncps_srv.shutdown()

    assert (
        post_build._has_upstream_signature(
            {"signatures": ["devcontainer-local-1:AAAA"]}, "devcontainer-local-1"
        )
        is False
    )
    assert (
        post_build._has_upstream_signature(
            {"signatures": ["cache.nixos.org-1:AAAA"]}, "devcontainer-local-1"
        )
        is True
    )

    # Unreadable or over-limit existing .drv fails closed.
    if os.geteuid() != 0:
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
            store_root, {}, temp_dir=staging_dir
        )
        try:
            assert file_size == len(b"nar-stream-payload"), file_size
            assert len(file_nix32) == 52, file_nix32
            assert tmp_nar.read_bytes() == b"nar-stream-payload"
        finally:
            tmp_nar.unlink(missing_ok=True)

        try:
            post_build.dump_and_compress_nar(
                store_root, {"FAIL_DUMP": "1"}, temp_dir=staging_dir
            )
        except RuntimeError as exc:
            assert "nix store dump-path failed (2)" in str(exc), exc
            assert len(str(exc)) <= post_build.STDERR_CAPTURE_LIMIT + 128
        else:
            raise AssertionError("Expected RuntimeError when dump-path fails")

        try:
            post_build.dump_and_compress_nar(
                store_root, {"FAIL_ZSTD": "1"}, temp_dir=staging_dir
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

    # Pass 1 (online mode): idle-only pools and manual chromium-git remain untouched.
    online_res = cache_gc.run_prune(
        cache_layout_path=layout_path,
        target_overrides=overrides,
        max_age_days=30.0,
        pool_max_bytes=1024,
        grace_seconds=600.0,
        idle=False,
        dry_run=False,
        now=now,
        uv_bin=None,
    )
    assert "nix" not in online_res["pools"]
    assert old_crate_src.exists()
    assert gomod_ro.exists()
    assert pip_old.exists()
    assert gradle_old_log.exists()
    assert chromium_pack.exists()
    assert online_res["pools"]["chromium-git"]["sizeBytes"] == 16384

    try:
        # Dry-run idle check must not mutate permissions on locked directories.
        cache_gc.run_prune(
            cache_layout_path=layout_path,
            target_overrides=overrides,
            max_age_days=30.0,
            pool_max_bytes=1024,
            grace_seconds=600.0,
            idle=True,
            dry_run=True,
            now=now + 602.0,
            uv_bin=None,
        )
        assert stat.S_IMODE(os.lstat(gobuild_locked).st_mode) == 0

        # Pass 2 (idle mode): removes expired Cargo src, pip wheel, and Gradle daemon log,
        # clears over-quota Gradle cache subdirs while preserving user config,
        # resets over-quota 0555 GOMODCACHE, preserves manual chromium-git pack,
        # and leaves sentinel untouched.
        idle_res = cache_gc.run_prune(
            cache_layout_path=layout_path,
            target_overrides=overrides,
            max_age_days=30.0,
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
        (
            "unsupported-nix-tombstone",
            [{**base_mount, "prune": {"strategy": "nix-tombstone", "maxBytes": 1024}}],
        ),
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
        test_init_readiness(work_dir / "init")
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
        test_uv_cache_requires_idle(work_dir / "uv")
        test_online_npm_grace(work_dir / "npm")
        test_prune_caches_and_symlink_safety(work_dir / "gc")
        test_internal_symlinks_and_archive_mtime(work_dir / "symlinks-mtime")
        test_dry_run_accounting_locked_dirs_and_quota_reset(work_dir / "dry-run-quota")
        test_cache_layout_schema_validation(work_dir / "schema")
    print("CHECK_RUNTIME_CACHE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
