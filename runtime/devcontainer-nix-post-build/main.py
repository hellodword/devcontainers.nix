#!/usr/bin/env python3
"""Publish signed Nix build outputs to ncps from the post-build hook."""

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import BinaryIO

sys.path.insert(0, "@runtimeLibrary@")
import devcontainer_state as state

NIX = ["@nix@", "--extra-experimental-features", "nix-command"]
STORE_PATH = re.compile(r"/nix/store/([0-9a-df-np-sv-z]{32})-[^/]+")


def nix(*args: str | Path) -> str:
    return subprocess.check_output(
        [*NIX, *args], text=True, stderr=subprocess.PIPE
    ).strip()


def drv_disables_substitutes(drv_path: str) -> bool:
    if not drv_path or not Path(drv_path).exists():
        return False
    data = json.loads(nix("derivation", "show", drv_path))
    (drv,) = data["derivations"].values()
    attrs = drv.get("structuredAttrs", drv["env"])
    return attrs.get("allowSubstitutes", True) in (False, "", "0", "false")


def path_info(paths: list[str]) -> dict:
    return json.loads(nix("path-info", "--json", "--json-format", "1", *paths))


def remote_has_narinfo(addr: str, store_hash: str) -> bool:
    with closing(http.client.HTTPConnection(addr, timeout=2)) as conn:
        conn.request("HEAD", f"/{store_hash}.narinfo")
        with conn.getresponse() as response:
            return response.status == 200


def put(addr: str, path: str, body: BinaryIO | bytes, size: int) -> None:
    nar = path.startswith("nar/")
    headers = {
        "Content-Type": "application/x-nix-nar" if nar else "text/x-nix-narinfo",
        "Content-Length": str(size),
    }
    with closing(
        http.client.HTTPConnection(addr, timeout=60, blocksize=262144)
    ) as conn:
        conn.request("PUT", f"/upload/{path}", body, headers)
        with conn.getresponse() as response:
            if response.status in {200, 201, 204} or (nar and response.status == 409):
                return
            detail = response.read(512).decode("utf-8", "replace").strip()
            raise RuntimeError(
                f"PUT /upload/{path} failed with HTTP {response.status}: {detail}"
            )


def dump_and_compress_nar(path: str, output: BinaryIO) -> None:
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(
            [*NIX, "store", "dump-path", "--", path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
        ) as dump,
    ):
        assert dump.stdout is not None
        with dump.stdout:
            zstd = subprocess.run(
                ["@zstd@", "-T0", "-3", "-q", "-c"],
                stdin=dump.stdout,
                stdout=output,
                stderr=errors,
                check=False,
            )
        if dump.wait() or zstd.returncode:
            errors.seek(0)
            detail = errors.read(16384).decode("utf-8", "replace").strip()
            raise RuntimeError(
                f"nix store dump-path ({dump.returncode}) | zstd ({zstd.returncode}): {detail}"
            )


def publish_path(
    addr: str, path: str, store_hash: str, info: dict, key_name: str
) -> None:
    signature = next(
        (sig for sig in info["signatures"] if sig.startswith(f"{key_name}:")), None
    )
    if not signature:
        raise RuntimeError(f"missing {key_name} signature for {path}")
    nar_hash = nix(
        "hash", "convert", "--hash-algo", "sha256", "--to", "nix32", info["narHash"]
    )
    references = sorted(Path(ref).name for ref in info["references"])

    with tempfile.NamedTemporaryFile(suffix=".nar.zst") as nar:
        dump_and_compress_nar(path, nar)
        size = nar.tell()
        if not size:
            raise RuntimeError(f"empty compressed NAR stream for {path}")
        file_hash = nix("hash", "file", "--type", "sha256", "--base32", nar.name)
        url = f"nar/{file_hash}.nar.zst"
        nar.seek(0)
        put(addr, url, nar, size)

    lines = [
        f"StorePath: {path}",
        f"URL: {url}",
        "Compression: zstd",
        f"FileHash: sha256:{file_hash}",
        f"FileSize: {size}",
        f"NarHash: sha256:{nar_hash}",
        f"NarSize: {info['narSize']}",
        f"References: {' '.join(references)}",
    ]
    if info.get("deriver"):
        lines.append(f"Deriver: {Path(info['deriver']).name}")
    if info.get("ca"):
        lines.append(f"CA: {info['ca']}")
    lines.append(f"Sig: {signature}")
    payload = ("\n".join(lines) + "\n").encode("ascii")
    put(addr, f"{store_hash}.narinfo", payload, len(payload))


def publish_outputs(key_file: Path) -> None:
    addr = os.environ.get("DEVCONTAINER_SHARED_CACHE_ADDR", "").strip()
    outputs = {
        path: match[1]
        for path in os.environ.get("OUT_PATHS", "").split()
        if (match := STORE_PATH.fullmatch(path))
    }
    if (
        not outputs
        or not addr
        or drv_disables_substitutes(os.environ.get("DRV_PATH", ""))
    ):
        return
    _, _, addr = state.parse_cache_endpoint(addr)
    key_name = state.load_nix_secret_key_file(key_file)
    if key_name is None:
        return

    infos = path_info(list(outputs))
    pending = [
        path
        for path, store_hash in outputs.items()
        if all(sig.startswith(f"{key_name}:") for sig in infos[path]["signatures"])
        and not remote_has_narinfo(addr, store_hash)
    ]
    if pending:
        nix("store", "sign", "--key-file", key_file, *pending)
        signed = path_info(pending)
        for path in pending:
            publish_path(addr, path, outputs[path], signed[path], key_name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upload-key",
        type=Path,
        default=state.DEFAULT_UPLOAD_KEY_PATH,
        help="Path to the Nix Ed25519 upload secret key (default: %(default)s)",
    )
    args = parser.parse_args()
    try:
        publish_outputs(args.upload_key)
    except (
        state.StateError,
        http.client.HTTPException,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        if os.environ.get("DEVCONTAINER_NIX_CACHE_DEBUG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            print(f"devcontainer-nix-post-build: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
