#!/usr/bin/env python3
"""Publish OCI manifest with preserved digest, immutable SHA tag, and master advancement check."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

HEX40_RE = re.compile(r"^[0-9a-f]{40}\Z")
SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
MAX_LOCK_INPUT_HOPS = 256
NOT_FOUND_PATTERNS = (
    "manifest unknown",
    "name unknown",
    "not found",
    "status code 404",
    "404 (not found)",
)


class PublishError(RuntimeError):
    """Fatal publication error preserving existing remote state."""


def parse_local_oci_digests(oci_dir: Path) -> dict[str, str]:
    index_path = oci_dir / "index.json"
    if not index_path.is_file():
        raise PublishError(f"Missing index.json in {oci_dir}")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as err:
        raise PublishError(f"Cannot read {index_path}: {err}") from err
    if not isinstance(index, dict):
        raise PublishError(f"Expected a JSON object in {index_path}")
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise PublishError(f"Expected a non-empty manifests list in {index_path}")

    seen_digests: set[str] = set()
    latest_digest = None
    for desc in manifests:
        if not isinstance(desc, dict):
            raise PublishError(f"Invalid manifest descriptor in {index_path}")
        expected_digest = desc.get("digest")
        if not isinstance(expected_digest, str) or not SHA256_DIGEST_RE.match(
            expected_digest
        ):
            raise PublishError(
                f"Invalid manifest digest in {index_path}: {expected_digest!r}"
            )
        blob = oci_dir / "blobs" / "sha256" / expected_digest.split(":", 1)[1]
        if not blob.is_file():
            raise PublishError(f"Missing manifest blob {blob}")
        try:
            raw = blob.read_bytes()
        except OSError as err:
            raise PublishError(f"Cannot read manifest blob {blob}: {err}") from err
        actual_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        if actual_digest != expected_digest:
            raise PublishError(
                f"Local OCI manifest digest mismatch: {actual_digest} != {expected_digest}"
            )

        annotations = desc.get("annotations")
        if annotations is not None and not isinstance(annotations, dict):
            raise PublishError(f"Invalid manifest annotations in {index_path}")
        seen_digests.add(expected_digest)
        ref_name = (annotations or {}).get("org.opencontainers.image.ref.name")
        if ref_name == "latest":
            if latest_digest is not None:
                raise PublishError(
                    f"Duplicate latest manifest descriptor in {index_path}"
                )
            latest_digest = expected_digest

    if latest_digest is None:
        raise PublishError(
            f"Expected exactly one latest manifest descriptor in {index_path}"
        )
    if len(seen_digests) != 1:
        raise PublishError(
            f"Expected a single manifest digest in {index_path}, got {sorted(seen_digests)}"
        )
    return {"latest": latest_digest}


def read_locked_core_sha(flake_lock: Path) -> str:
    try:
        if not flake_lock.is_file():
            return "unknown"
        data = json.loads(flake_lock.read_text(encoding="utf-8"))
        nodes = data["nodes"]
        root_name = data.get("root", "root")
        if not isinstance(nodes, dict) or not isinstance(root_name, str):
            return "unknown"

        visited: set[tuple[str, str]] = set()
        remaining_hops = MAX_LOCK_INPUT_HOPS

        def resolve_input(node: str, name: str) -> str:
            nonlocal remaining_hops
            if remaining_hops == 0:
                raise ValueError("core input exceeds the hop limit")
            remaining_hops -= 1
            target = nodes[node]["inputs"][name]
            if isinstance(target, str):
                return target
            if not isinstance(target, list) or not target:
                raise ValueError("expected a node name or non-empty follows path")

            edge = (node, name)
            if edge in visited:
                raise ValueError("cyclic follows path")
            visited.add(edge)
            # A follows path starts at the lock root, even inside another path.
            node = root_name
            for part in target:
                if not isinstance(part, str):
                    raise TypeError("expected an input name in follows path")
                node = resolve_input(node, part)
            visited.remove(edge)
            return node

        core_node = resolve_input(root_name, "core")
        rev = nodes[core_node]["locked"]["rev"]
    except (OSError, KeyError, TypeError, ValueError):
        return "unknown"
    return rev if isinstance(rev, str) and HEX40_RE.match(rev) else "unknown"


def skopeo_auth_args(authfile: Path | None) -> list[str]:
    if authfile is not None:
        return ["--authfile", str(authfile)]
    return []


def resolve_oci_dir(oci_dir: Path | None, manifest_path: Path | None) -> Path:
    if oci_dir is not None:
        return oci_dir.resolve()
    if manifest_path is None or not manifest_path.is_file():
        raise PublishError("Provide --oci-dir or an existing --manifest file")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for group in manifest.get("groups") or []:
        if group.get("name") == "build":
            for entry in group.get("entries") or []:
                if entry.get("name") == "oci" and entry.get("outputs"):
                    return Path(entry["outputs"][0]).resolve()
    raise PublishError(f"Could not find build/oci output in {manifest_path}")


@contextmanager
def prepared_authfile(
    *,
    registry: str,
    tls_verify: bool,
    authfile: Path | None,
    login_env: bool,
):
    if not login_env:
        yield authfile
        return
    actor = os.environ.get("GITHUB_ACTOR", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not actor or not token:
        raise PublishError(
            "GITHUB_ACTOR and GITHUB_TOKEN must be set when --login-env is enabled"
        )
    with tempfile.TemporaryDirectory(prefix="ghcr-auth-") as tmp_dir:
        temp_auth = Path(tmp_dir) / "auth.json"
        res = subprocess.run(
            [
                "skopeo",
                "login",
                registry,
                f"--tls-verify={'true' if tls_verify else 'false'}",
                "--username",
                actor,
                "--password-stdin",
                "--authfile",
                str(temp_auth),
            ],
            input=token,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if res.returncode != 0:
            raise PublishError(
                f"skopeo login failed for {registry} (exit {res.returncode}): {res.stderr.strip()}"
            )
        yield temp_auth


def inspect_remote_digest(
    target_ref: str,
    *,
    tls_verify: bool,
    authfile: Path | None,
) -> str | None:
    cmd = [
        "skopeo",
        "--insecure-policy",
        "inspect",
        "--raw",
        f"--tls-verify={'true' if tls_verify else 'false'}",
        *skopeo_auth_args(authfile),
        f"docker://{target_ref}",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False, timeout=120)
    if res.returncode == 0:
        if not res.stdout:
            raise PublishError(f"Empty raw manifest returned for {target_ref}")
        return "sha256:" + hashlib.sha256(res.stdout).hexdigest()

    stderr_text = res.stderr.decode("utf-8", errors="replace").strip()
    lowered = stderr_text.lower()
    if any(pat in lowered for pat in NOT_FOUND_PATTERNS):
        return None
    raise PublishError(
        f"Failed to inspect remote tag {target_ref} (exit {res.returncode}): {stderr_text}"
    )


def copy_preserving_digest(
    oci_dir: Path,
    ref_name: str,
    target_ref: str,
    expected_digest: str,
    *,
    tls_verify: bool,
    authfile: Path | None,
) -> str:
    cmd = [
        "skopeo",
        "--insecure-policy",
        "copy",
        "--preserve-digests",
        f"--dest-tls-verify={'true' if tls_verify else 'false'}",
        *skopeo_auth_args(authfile),
        f"oci:{oci_dir}:{ref_name}",
        f"docker://{target_ref}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=1800)
    if res.returncode != 0:
        raise PublishError(
            f"skopeo copy failed for {target_ref} (exit {res.returncode}): {res.stderr.strip()}"
        )
    verified = inspect_remote_digest(
        target_ref, tls_verify=tls_verify, authfile=authfile
    )
    if verified != expected_digest:
        raise PublishError(
            f"Remote manifest digest mismatch after pushing {target_ref}: "
            f"remote {verified} != expected {expected_digest}"
        )
    return verified


def query_remote_branch_sha(git_remote: str, expected_ref: str) -> str:
    res = subprocess.run(
        ["git", "ls-remote", "--exit-code", git_remote, expected_ref],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if res.returncode != 0:
        raise PublishError(
            f"git ls-remote failed for {git_remote} {expected_ref} (exit {res.returncode}): "
            f"{res.stderr.strip()}"
        )
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == expected_ref:
            sha = parts[0].lower()
            if not HEX40_RE.match(sha):
                raise PublishError(f"Unexpected commit SHA from git ls-remote: {sha!r}")
            return sha
    raise PublishError(f"Ref {expected_ref} not found in {git_remote}")


def render_markdown_summary(result: dict) -> str:
    image_base = f"{result['registry']}/{result['repository']}"
    latest_digest = result["localDigests"]["latest"]
    lines = [
        "## Devcontainer OCI Release Summary",
        "",
        f"- **Product commit**: `{result['commitSha']}`",
        f"- **Locked `core` commit (`flake.lock`)**: `{result['coreSha']}`",
        f"- **CI Action commit**: `{result['actionSha'] or 'local'}`",
        f"- **Manifest digest**: `{latest_digest}`",
        "",
        "### Tag Publication Status",
        "",
        "| Tag | Status | Remote Digest / Note |",
        "| --- | --- | --- |",
    ]
    for tag_name, info in result["tags"].items():
        note = info.get("digest") or info.get("reason") or ""
        lines.append(f"| `{image_base}:{tag_name}` | `{info['status']}` | `{note}` |")
    lines.extend(
        [
            "",
            "### Digest-Pinned Pull Command",
            "",
            "```bash",
            f"docker pull {image_base}@{latest_digest}",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def validate_action_sha(flake_lock: Path, raw_action_sha: str) -> tuple[str, str]:
    core_sha = read_locked_core_sha(flake_lock)
    action_sha = raw_action_sha.strip().lower()
    if raw_action_sha:
        if not HEX40_RE.match(action_sha):
            raise PublishError(
                f"--action-sha must be a 40-character lowercase hex SHA, got {raw_action_sha!r}"
            )
        if not HEX40_RE.match(core_sha):
            raise PublishError(
                f"--action-sha requires a valid locked core revision (40 lowercase hex characters) in {flake_lock}"
            )
        if action_sha != core_sha:
            raise PublishError(
                f"CI action commit ({action_sha}) does not match locked core commit in {flake_lock} ({core_sha})"
            )
    return core_sha, action_sha


def publish(args: argparse.Namespace) -> dict:
    core_sha, action_sha = validate_action_sha(args.flake_lock, args.action_sha)
    tls_verify = args.tls_verify == "true"
    with prepared_authfile(
        registry=args.registry,
        tls_verify=tls_verify,
        authfile=args.authfile,
        login_env=args.login_env,
    ) as active_authfile:
        if args.preflight_only:
            if active_authfile is None:
                raise PublishError(
                    "--preflight-only requires --login-env or --authfile"
                )
            result: dict[str, str] = {"preflight": "ok", "registry": args.registry}
            if args.action_sha:
                result["coreSha"] = core_sha
                result["actionSha"] = action_sha
            print(json.dumps(result, sort_keys=True))
            return result

        if not args.commit_sha or not args.git_remote:
            raise PublishError("--commit-sha and --git-remote are required")
        commit_sha = args.commit_sha.strip().lower()
        if not HEX40_RE.match(commit_sha):
            raise PublishError(
                f"--commit-sha must be a 40-character lowercase hex SHA, got {args.commit_sha!r}"
            )

        oci_dir = resolve_oci_dir(args.oci_dir, args.manifest)
        return _publish_with_auth(
            args,
            oci_dir,
            commit_sha,
            tls_verify,
            active_authfile,
            core_sha=core_sha,
            action_sha=action_sha,
        )


def verify_release_image_labels(
    oci_dir: Path, manifest_digest: str, commit_sha: str
) -> None:
    manifest_blob = oci_dir / "blobs" / "sha256" / manifest_digest.split(":", 1)[1]
    manifest = json.loads(manifest_blob.read_text(encoding="utf-8"))
    cfg_desc = manifest.get("config") or {}
    cfg_digest = cfg_desc.get("digest")
    if not isinstance(cfg_digest, str) or not SHA256_DIGEST_RE.match(cfg_digest):
        raise PublishError(
            f"Unsupported config digest in {manifest_blob}: {cfg_digest!r}"
        )
    cfg_blob = oci_dir / "blobs" / "sha256" / cfg_digest.split(":", 1)[1]
    if not cfg_blob.is_file():
        raise PublishError(f"Missing config blob {cfg_blob}")
    cfg_raw = cfg_blob.read_bytes()
    actual_cfg_digest = "sha256:" + hashlib.sha256(cfg_raw).hexdigest()
    if actual_cfg_digest != cfg_digest:
        raise PublishError(
            f"Local OCI config digest mismatch: {actual_cfg_digest} != {cfg_digest}"
        )
    cfg = json.loads(cfg_raw.decode("utf-8"))
    labels = (cfg.get("config") or {}).get("Labels") or {}
    dirty_label = labels.get("devcontainers.nix.dirty")
    if dirty_label != "false":
        raise PublishError(
            f"Refusing to publish dirty OCI build (devcontainers.nix.dirty={dirty_label!r})"
        )
    image_rev = labels.get("org.opencontainers.image.revision")
    if image_rev != commit_sha:
        raise PublishError(
            f"OCI label org.opencontainers.image.revision ({image_rev!r}) does not match --commit-sha ({commit_sha!r})"
        )


def _publish_with_auth(
    args: argparse.Namespace,
    oci_dir: Path,
    commit_sha: str,
    tls_verify: bool,
    authfile: Path | None,
    *,
    core_sha: str,
    action_sha: str,
) -> dict:
    image_base = f"{args.registry}/{args.repository}"
    local_digests = parse_local_oci_digests(oci_dir)
    expected = local_digests["latest"]
    verify_release_image_labels(oci_dir, expected, commit_sha)
    tags_report: dict[str, dict[str, str]] = {}

    sha_tag = f"sha-{commit_sha}"
    sha_ref = f"{image_base}:{sha_tag}"
    existing = inspect_remote_digest(sha_ref, tls_verify=tls_verify, authfile=authfile)
    if existing is not None:
        if existing != expected:
            raise PublishError(
                f"Digest conflict on immutable tag {sha_ref}: "
                f"remote already holds {existing}, refusing to overwrite with {expected}"
            )
        tags_report[sha_tag] = {
            "status": "reused",
            "digest": existing,
        }
    else:
        verified = copy_preserving_digest(
            oci_dir,
            "latest",
            sha_ref,
            expected,
            tls_verify=tls_verify,
            authfile=authfile,
        )
        tags_report[sha_tag] = {
            "status": "published",
            "digest": verified,
        }

    remote_master = query_remote_branch_sha(args.git_remote, args.expected_master_ref)
    if remote_master != commit_sha:
        tags_report["latest"] = {
            "status": "skipped",
            "reason": f"{args.expected_master_ref} advanced to {remote_master} (expected {commit_sha})",
        }
    else:
        latest_ref = f"{image_base}:latest"
        verified = copy_preserving_digest(
            oci_dir,
            "latest",
            latest_ref,
            expected,
            tls_verify=tls_verify,
            authfile=authfile,
        )
        tags_report["latest"] = {
            "status": "published",
            "digest": verified,
        }

    result = {
        "registry": args.registry,
        "repository": args.repository,
        "commitSha": commit_sha,
        "coreSha": core_sha,
        "actionSha": action_sha,
        "expectedMasterRef": args.expected_master_ref,
        "localDigests": local_digests,
        "tags": tags_report,
    }

    if env_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        summary_path = Path(env_summary)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with summary_path.open("a", encoding="utf-8") as handle:
            handle.write(render_markdown_summary(result) + "\n")

    print(json.dumps(result, sort_keys=True))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--oci-dir", type=Path, default=None, help="Path to OCI layout directory"
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to nix-ci manifest.json used to resolve build/oci output",
    )
    parser.add_argument(
        "--registry", default="ghcr.io", help="Target OCI registry host"
    )
    parser.add_argument(
        "--repository",
        default="hellodword/devcontainers-dev",
        help="Target OCI repository path",
    )
    parser.add_argument(
        "--commit-sha", default="", help="40-character product commit SHA"
    )
    parser.add_argument(
        "--expected-master-ref",
        default="refs/heads/master",
        help="Git ref verified against --git-remote before moving floating :latest",
    )
    parser.add_argument(
        "--git-remote", default="", help="Upstream Git remote URL or path"
    )
    parser.add_argument(
        "--flake-lock",
        type=Path,
        default=Path("flake.lock"),
        help="Path to flake.lock for recording locked core revision",
    )
    parser.add_argument(
        "--action-sha",
        default="",
        help="Running CI composite action commit SHA (must match the locked core revision)",
    )
    parser.add_argument(
        "--tls-verify",
        choices=("true", "false"),
        default="true",
        help="Verify registry TLS certificates (set false only for local loopback test registries)",
    )
    parser.add_argument(
        "--authfile", type=Path, default=None, help="Optional skopeo authfile path"
    )
    parser.add_argument(
        "--login-env",
        action="store_true",
        help="Authenticate skopeo using GITHUB_ACTOR and GITHUB_TOKEN in a temporary authfile",
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Verify registry credentials and exit without publishing tags",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        publish(args)
    except PublishError as err:
        print(f"publish error: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
