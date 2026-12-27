#!/usr/bin/env python3
"""Signed single-path Nix binary cache publisher to ncps invoked via post-build-hook."""

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, "@runtimeLibrary@")
import devcontainer_state as state

NIX_BIN = "@nix@"
ZSTD_BIN = "@zstd@"

STORE_HASH_RE = re.compile(r"^[0-9a-df-np-sv-z]{32}$")
ATERM_NO_SUBST_RE = re.compile(r'\("allowSubstitutes","(?:|0|false)"\)')
STRUCTURED_NO_SUBST_RE = re.compile(r'\\"allowSubstitutes\\"\s*:\s*false\b')
CHUNK_BYTES = 262144
MAX_DRV_INSPECT_BYTES = 32 * 1024 * 1024
STDERR_CAPTURE_LIMIT = 16384
HEAD_TIMEOUT = 2.0
UPLOAD_TIMEOUT = 60.0

ed25519_public_key = state.ed25519_public_key
ed25519_sign = state.ed25519_sign


def debug_enabled(environ: dict[str, str]) -> bool:
    return environ.get("DEVCONTAINER_NIX_CACHE_DEBUG", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def drv_disables_substitutes(drv_path_str: str) -> bool:
    if not drv_path_str:
        return False
    drv_path = Path(drv_path_str)
    try:
        st = drv_path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DRV_INSPECT_BYTES:
        return True
    try:
        with drv_path.open("rb") as handle:
            raw = handle.read(MAX_DRV_INSPECT_BYTES + 1)
    except OSError:
        return True
    if len(raw) > MAX_DRV_INSPECT_BYTES:
        return True
    text = raw.decode("utf-8", errors="replace")
    return bool(
        ATERM_NO_SUBST_RE.search(text)
        or ('"__json","' in text and STRUCTURED_NO_SUBST_RE.search(text))
    )


def store_hash_of(store_path: str) -> str | None:
    if not store_path.startswith("/nix/store/"):
        return None
    name = store_path.removeprefix("/nix/store/")
    if "/" in name or "-" not in name:
        return None
    prefix = name.split("-", 1)[0]
    if not STORE_HASH_RE.fullmatch(prefix):
        return None
    return prefix


def resolve_upload_key(
    upload_key_override: Path | None = None,
) -> tuple[str, bytes, bytes] | None:
    key_path = (
        upload_key_override
        if upload_key_override is not None
        else state.DEFAULT_UPLOAD_KEY_PATH
    )
    return state.load_nix_secret_key_file(key_path)


def query_path_info(paths: list[str], environ: dict[str, str]) -> dict[str, dict]:
    clean_env = dict(environ)
    clean_env["NIX_PAGER"] = "cat"
    proc = subprocess.run(
        [
            NIX_BIN,
            "--extra-experimental-features",
            "nix-command",
            "path-info",
            "--json",
            "--json-format",
            "1",
            "--stdin",
        ],
        input="".join(f"{p}\n" for p in paths),
        capture_output=True,
        text=True,
        env=clean_env,
        check=True,
    )
    parsed = json.loads(proc.stdout or "{}")
    if not isinstance(parsed, dict):
        raise TypeError("unexpected JSON payload from nix path-info")
    return parsed


def _normalize_references(references: list[str]) -> tuple[list[str], list[str]]:
    full_refs = sorted(
        {
            ref if ref.startswith("/nix/store/") else f"/nix/store/{Path(ref).name}"
            for ref in references
            if ref
        }
    )
    ref_basenames = [Path(ref).name for ref in full_refs]
    return full_refs, ref_basenames


def narinfo_fingerprint(
    store_path: str,
    *,
    nar_hash: str,
    nar_size: int,
    references: list[str],
) -> bytes:
    full_refs, _ = _normalize_references(references)
    return f"1;{store_path};{nar_hash};{nar_size};{','.join(full_refs)}".encode("ascii")


def sign_narinfo_fingerprint(
    key_name: str, seed: bytes, pub: bytes, fingerprint: bytes
) -> str:
    sig_raw = ed25519_sign(seed, pub, fingerprint)
    return f"{key_name}:{base64.b64encode(sig_raw).decode('ascii')}"


def format_narinfo(
    store_path: str,
    *,
    file_nix32: str,
    file_size: int,
    nar_hash: str,
    nar_size: int,
    references: list[str],
    deriver: str | None,
    ca: str | None,
    signature: str,
) -> bytes:
    _, ref_names = _normalize_references(references)
    lines = [
        f"StorePath: {store_path}",
        f"URL: nar/{file_nix32}.nar.zst",
        "Compression: zstd",
        f"FileHash: sha256:{file_nix32}",
        f"FileSize: {file_size}",
        f"NarHash: {nar_hash}",
        f"NarSize: {nar_size}",
        f"References: {' '.join(ref_names)}",
    ]
    if deriver:
        lines.append(f"Deriver: {Path(deriver).name}")
    if ca:
        lines.append(f"CA: {ca}")
    lines.append(f"Sig: {signature}")
    return ("\n".join(lines) + "\n").encode("ascii")


def _has_upstream_signature(info: dict, local_key_name: str) -> bool:
    signatures = info.get("signatures") or []
    if not isinstance(signatures, list):
        return False
    for raw_sig in signatures:
        if not isinstance(raw_sig, str):
            continue
        sig = raw_sig.strip()
        if not sig:
            continue
        if sig.split(":", 1)[0] != local_key_name:
            return True
    return False


def _remote_has_narinfo(formatted_addr: str, store_hash: str) -> bool:
    conn = http.client.HTTPConnection(formatted_addr, timeout=HEAD_TIMEOUT)
    try:
        conn.request("HEAD", f"/{store_hash}.narinfo")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    finally:
        conn.close()


def _upload_nar_file(
    formatted_addr: str, file_nix32: str, nar_path: Path, file_size: int
) -> None:
    target = f"/upload/nar/{file_nix32}.nar.zst"
    conn = http.client.HTTPConnection(formatted_addr, timeout=UPLOAD_TIMEOUT)
    try:
        conn.putrequest("PUT", target)
        conn.putheader("Content-Type", "application/x-nix-nar")
        conn.putheader("Content-Length", str(file_size))
        conn.endheaders()
        sent = 0
        with nar_path.open("rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
        if sent != file_size:
            raise RuntimeError(
                f"short read while streaming {nar_path}: {sent} != {file_size}"
            )
        resp = conn.getresponse()
        body = resp.read(512)
        if resp.status not in {200, 201, 204, 409}:
            detail = body.decode("utf-8", "replace").strip()
            raise RuntimeError(f"PUT {target} failed with HTTP {resp.status}: {detail}")
    finally:
        conn.close()


def _upload_narinfo(
    formatted_addr: str, store_hash: str, narinfo_payload: bytes
) -> None:
    target = f"/upload/{store_hash}.narinfo"
    conn = http.client.HTTPConnection(formatted_addr, timeout=UPLOAD_TIMEOUT)
    try:
        conn.request(
            "PUT",
            target,
            body=narinfo_payload,
            headers={
                "Content-Type": "text/x-nix-narinfo",
                "Content-Length": str(len(narinfo_payload)),
            },
        )
        resp = conn.getresponse()
        body = resp.read(512)
        if resp.status not in {200, 201, 204}:
            detail = body.decode("utf-8", "replace").strip()
            raise RuntimeError(f"PUT {target} failed with HTTP {resp.status}: {detail}")
    finally:
        conn.close()


def _drain_stream_bounded(
    stream, limit: int = STDERR_CAPTURE_LIMIT
) -> tuple[threading.Thread, bytearray]:
    captured = bytearray()

    def _reader() -> None:
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                remaining = limit - len(captured)
                if remaining > 0:
                    captured.extend(chunk[:remaining])
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    return thread, captured


def dump_and_compress_nar(
    store_path: str,
    environ: dict[str, str],
    *,
    temp_dir: Path | None = None,
) -> tuple[Path, str, int]:
    fd, raw_tmp = tempfile.mkstemp(
        prefix="devcontainer-nar-",
        suffix=".tmp",
        dir=str(temp_dir) if temp_dir is not None else None,
    )
    tmp_nar = Path(raw_tmp)
    clean_env = dict(environ)
    clean_env["NIX_PAGER"] = "cat"
    dump_proc: subprocess.Popen | None = None
    zstd_proc: subprocess.Popen | None = None
    dump_err_thread: threading.Thread | None = None
    zstd_err_thread: threading.Thread | None = None
    try:
        dump_proc = subprocess.Popen(
            [
                NIX_BIN,
                "--extra-experimental-features",
                "nix-command",
                "store",
                "dump-path",
                "--",
                store_path,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean_env,
        )
        assert dump_proc.stdout is not None
        assert dump_proc.stderr is not None
        dump_err_thread, dump_err_buf = _drain_stream_bounded(dump_proc.stderr)
        zstd_proc = subprocess.Popen(
            [ZSTD_BIN, "-T0", "-3", "-q", "-c"],
            stdin=dump_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean_env,
        )
        dump_proc.stdout.close()
        assert zstd_proc.stdout is not None
        assert zstd_proc.stderr is not None
        zstd_err_thread, zstd_err_buf = _drain_stream_bounded(zstd_proc.stderr)

        hasher = hashlib.sha256()
        file_size = 0
        with os.fdopen(fd, "wb") as out_handle:
            fd = -1
            while True:
                chunk = zstd_proc.stdout.read(CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
                file_size += len(chunk)
                out_handle.write(chunk)
            out_handle.flush()
        zstd_proc.stdout.close()

        zstd_proc.wait()
        dump_proc.wait()
        zstd_err_thread.join()
        dump_err_thread.join()
        if dump_proc.returncode != 0:
            raise RuntimeError(
                f"nix store dump-path failed ({dump_proc.returncode}): {dump_err_buf.decode('utf-8', 'replace').strip()}"
            )
        if zstd_proc.returncode != 0:
            raise RuntimeError(
                f"zstd failed ({zstd_proc.returncode}): {zstd_err_buf.decode('utf-8', 'replace').strip()}"
            )
        if file_size <= 0:
            raise RuntimeError(f"empty compressed NAR stream for {store_path}")
        return tmp_nar, state.to_nix32_sha256(hasher.digest()), file_size
    except BaseException:
        if fd >= 0:
            os.close(fd)
        if zstd_proc is not None and zstd_proc.poll() is None:
            zstd_proc.kill()
            zstd_proc.wait()
        if dump_proc is not None and dump_proc.poll() is None:
            dump_proc.kill()
            dump_proc.wait()
        if zstd_err_thread is not None:
            zstd_err_thread.join(timeout=2.0)
        if dump_err_thread is not None:
            dump_err_thread.join(timeout=2.0)
        tmp_nar.unlink(missing_ok=True)
        raise


def publish_outputs(
    environ: dict[str, str], *, upload_key_override: Path | None = None
) -> int:
    raw_out = environ.get("OUT_PATHS", "").strip()
    if not raw_out:
        return 0
    if drv_disables_substitutes(environ.get("DRV_PATH", "")):
        return 0

    raw_addr = environ.get("DEVCONTAINER_SHARED_CACHE_ADDR", "").strip()
    if not raw_addr:
        return 0
    _, _, formatted_addr = state.parse_cache_endpoint(
        raw_addr, "DEVCONTAINER_SHARED_CACHE_ADDR"
    )

    loaded_key = resolve_upload_key(upload_key_override)
    if loaded_key is None:
        return 0
    key_name, seed, pub = loaded_key

    pending: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for candidate in raw_out.split():
        if candidate in seen_paths:
            continue
        store_hash = store_hash_of(candidate)
        if store_hash is None:
            continue
        seen_paths.add(candidate)
        pending.append((candidate, store_hash))
    if not pending:
        return 0

    infos = query_path_info([item[0] for item in pending], environ)

    for store_path, store_hash in pending:
        info = infos.get(store_path)
        if not isinstance(info, dict):
            continue
        if _has_upstream_signature(info, key_name):
            continue
        nar_size = info.get("narSize")
        if not isinstance(nar_size, int) or nar_size < 0:
            continue
        nar_hash = state.normalize_sri_or_nix32_sha256(str(info.get("narHash") or ""))
        if _remote_has_narinfo(formatted_addr, store_hash):
            continue

        references = list(info.get("references") or [])
        fingerprint = narinfo_fingerprint(
            store_path,
            nar_hash=nar_hash,
            nar_size=nar_size,
            references=references,
        )
        signature = sign_narinfo_fingerprint(key_name, seed, pub, fingerprint)

        tmp_nar, file_nix32, file_size = dump_and_compress_nar(store_path, environ)
        try:
            _upload_nar_file(formatted_addr, file_nix32, tmp_nar, file_size)
        finally:
            tmp_nar.unlink(missing_ok=True)

        narinfo_payload = format_narinfo(
            store_path,
            file_nix32=file_nix32,
            file_size=file_size,
            nar_hash=nar_hash,
            nar_size=nar_size,
            references=references,
            deriver=info.get("deriver"),
            ca=info.get("ca"),
            signature=signature,
        )
        _upload_narinfo(formatted_addr, store_hash, narinfo_payload)

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upload-key",
        type=Path,
        default=None,
        help="Path to the Nix Ed25519 upload secret key (defaults to /run/devcontainer-nix-upload.key)",
    )
    args = parser.parse_args(argv)
    try:
        return publish_outputs(os.environ, upload_key_override=args.upload_key)
    except (
        state.StateError,
        http.client.HTTPException,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        TypeError,
        ValueError,
    ) as exc:
        if debug_enabled(os.environ):
            print(f"devcontainer-nix-post-build: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
