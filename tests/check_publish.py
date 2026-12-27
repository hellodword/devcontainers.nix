#!/usr/bin/env python3
"""Workflow 3 verification: digest-preserving OCI release, conflict protection, and recovery."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from compression import zstd

REPO_ROOT = Path(__file__).resolve().parent.parent


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def make_zstd_layer(files: dict[str, bytes]) -> tuple[bytes, str]:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o644
            info.uid = 1000
            info.gid = 1000
            info.mtime = 1
            tf.addfile(info, io.BytesIO(content))
    uncompressed = tar_buf.getvalue()
    diff_id = sha256_bytes(uncompressed)
    return zstd.compress(uncompressed), diff_id


def write_synthetic_manifest(
    dest: Path,
    *,
    commit_sha: str,
    marker: str,
    dirty: str = "false",
) -> dict[str, object]:
    blobs = dest / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    def write_blob(raw: bytes) -> dict[str, object]:
        digest = sha256_bytes(raw)
        (blobs / digest.split(":", 1)[1]).write_bytes(raw)
        return {"digest": digest, "size": len(raw)}

    base_zst, base_diff = make_zstd_layer(
        {"nix/store/base": f"base-{marker}\n".encode()}
    )
    base_desc = {
        **write_blob(base_zst),
        "mediaType": "application/vnd.oci.image.layer.v1.tar+zstd",
    }

    top_zst, top_diff = make_zstd_layer(
        {"etc/release-marker": f"latest-{marker}\n".encode()}
    )
    top_desc = {
        **write_blob(top_zst),
        "mediaType": "application/vnd.oci.image.layer.v1.tar+zstd",
    }
    config_obj = {
        "created": "1970-01-01T00:00:01Z",
        "architecture": "amd64",
        "os": "linux",
        "config": {
            "User": "vscode",
            "WorkingDir": "/workspaces",
            "Env": ["PATH=/usr/bin"],
            "Labels": {
                "org.opencontainers.image.revision": commit_sha,
                "org.opencontainers.image.version": commit_sha[:7],
                "devcontainers.nix.dirty": dirty,
            },
        },
        "rootfs": {
            "type": "layers",
            "diff_ids": [base_diff, top_diff],
        },
        "history": [
            {"created": "1970-01-01T00:00:01Z", "created_by": "base"},
            {"created": "1970-01-01T00:00:01Z", "created_by": "latest"},
        ],
    }
    cfg_raw = (json.dumps(config_obj, sort_keys=True) + "\n").encode("utf-8")
    cfg_desc = {
        **write_blob(cfg_raw),
        "mediaType": "application/vnd.oci.image.config.v1+json",
    }
    manifest_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": cfg_desc,
        "layers": [base_desc, top_desc],
    }
    manifest_raw = (json.dumps(manifest_obj, sort_keys=True) + "\n").encode("utf-8")
    return {
        **write_blob(manifest_raw),
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "annotations": {"org.opencontainers.image.ref.name": "latest"},
    }


def write_oci_index(dest: Path, manifests: list[object]) -> None:
    (dest / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": manifests}, indent=2) + "\n",
        encoding="utf-8",
    )


def build_synthetic_oci_layout(
    dest: Path,
    *,
    commit_sha: str,
    dirty: str = "false",
    marker: str = "v1",
) -> dict[str, str]:
    latest = write_synthetic_manifest(
        dest, commit_sha=commit_sha, dirty=dirty, marker=marker
    )
    (dest / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}) + "\n", encoding="utf-8"
    )
    write_oci_index(dest, [latest])
    return {"latest": str(latest["digest"])}


def registry_messages(log_path: Path) -> Iterator[str]:
    with log_path.open(encoding="utf-8", errors="replace") as log:
        for line in log:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                # Configuration errors can precede JSON logging.
                msg = line.strip() if not line.lstrip().startswith("{") else None
            else:
                msg = entry.get("msg") if isinstance(entry, dict) else None
            if not isinstance(msg, str) or not msg:
                continue
            yield re.sub(
                r"(?is)(authorization|password|passwd|secret|token|\$2[aby]\$).*",
                "[redacted]",
                msg[:256],
            )


def wait_for_registry(
    proc: subprocess.Popen, log_path: Path, expected_status: int
) -> str:
    deadline = time.monotonic() + 20
    addr = None
    last_probe = "no listening address"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            reason = f"registry exited early ({proc.returncode})"
            break
        if addr is None:
            for msg in registry_messages(log_path):
                match = re.fullmatch(
                    r"listening on (127\.0\.0\.1:([1-9][0-9]{0,4}))", msg
                )
                if match and int(match[2]) <= 65535:
                    addr = match[1]
                    break
        if addr is not None:
            try:
                with closing(http.client.HTTPConnection(addr, timeout=1)) as conn:
                    conn.request("GET", "/v2/")
                    with conn.getresponse() as resp:
                        if resp.status == expected_status:
                            return addr
                        last_probe = f"HTTP {resp.status}"
            except (OSError, http.client.HTTPException) as exc:
                last_probe = type(exc).__name__
        time.sleep(0.1)
    else:
        reason = f"Timed out waiting for registry /v2/ to return {expected_status}"
    tail = deque(registry_messages(log_path), maxlen=6)
    raise RuntimeError(f"{reason} (last: {last_probe}): {list(tail)!r}")


@contextmanager
def local_oci_registry(work_dir: Path, *, htpasswd_line: str | None = None):
    registry_bin = shutil.which("registry")
    if not registry_bin:
        raise RuntimeError("Missing 'registry' binary (docker-distribution) in PATH")
    storage_dir = work_dir / "registry-data"
    storage_dir.mkdir(parents=True, exist_ok=True)
    cfg_lines = [
        "version: 0.1",
        "log:",
        "  level: info",
        "  formatter: json",
        "storage:",
        "  filesystem:",
        f"    rootdirectory: {json.dumps(str(storage_dir))}",
        "  delete:",
        "    enabled: true",
        "http:",
        "  addr: 127.0.0.1:0",
    ]
    if htpasswd_line is not None:
        htpasswd_path = work_dir / "htpasswd"
        htpasswd_path.write_text(htpasswd_line + "\n", encoding="utf-8")
        cfg_lines.extend(
            [
                "auth:",
                "  htpasswd:",
                "    realm: Registry",
                f"    path: {json.dumps(str(htpasswd_path))}",
            ]
        )
    cfg_lines.append("")
    cfg_path = work_dir / "registry-config.yml"
    cfg_path.write_text("\n".join(cfg_lines), encoding="utf-8")
    log_path = work_dir / "registry.log"
    with log_path.open("wb") as log_handle:
        proc = subprocess.Popen(
            [registry_bin, "serve", str(cfg_path)],
            stdout=log_handle,
            stderr=log_handle,
        )
        try:
            yield wait_for_registry(
                proc, log_path, 401 if htpasswd_line is not None else 200
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def skopeo_raw_digest(image_ref: str) -> str:
    raw = subprocess.check_output(
        [
            "skopeo",
            "--insecure-policy",
            "inspect",
            "--raw",
            "--tls-verify=false",
            f"docker://{image_ref}",
        ],
        timeout=60,
    )
    return sha256_bytes(raw)


def git_cmd(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=cwd, text=True, timeout=30
    ).strip()


def commit_synthetic(repo: Path, filename: str, content: str, message: str) -> str:
    (repo / filename).write_text(content, encoding="utf-8")
    git_cmd(repo, "add", "--", filename)
    git_cmd(
        repo,
        "-c",
        "user.name=Publish Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-gpg-sign",
        "--quiet",
        "-m",
        message,
    )
    return git_cmd(repo, "rev-parse", "HEAD")


def run_publish_cli(
    publish_bin: Path, args: list[str], *, env: dict[str, str] | None = None
) -> dict:
    out = subprocess.check_output(
        [str(publish_bin), *args],
        env=env,
        text=True,
        timeout=120,
    ).strip()
    return json.loads(out)


def core_lock(rev: object) -> dict:
    return {
        "nodes": {
            "root": {"inputs": {"core": "core"}},
            "core": {"locked": {"rev": rev}},
        }
    }


def invalid_core_locks(work_dir: Path) -> Iterator[Path]:
    def follows_lock(**inputs: object) -> str:
        root = {"inputs": inputs, "locked": {"rev": "a" * 40}}
        return json.dumps({"version": 7, "root": "root", "nodes": {"root": root}})

    yield work_dir / "missing.lock"
    directory = work_dir / "dir.lock"
    directory.mkdir(exist_ok=True)
    yield directory
    for name, contents in {
        "malformed.lock": "{",
        "non-object.lock": "[]",
        "non-object-nodes.lock": json.dumps({"nodes": []}),
        "non-string-root.lock": json.dumps({**core_lock("a" * 40), "root": []}),
        "missing-core.lock": json.dumps(
            {"nodes": {"root": {"inputs": {"core": "core"}}}}
        ),
        "empty-follows.lock": follows_lock(core=[]),
        "missing-followed-input.lock": follows_lock(core=["missing"]),
        "non-string-follows.lock": follows_lock(core=["alias"], alias=[1]),
        "non-string-target.lock": follows_lock(core=["alias"], alias=1),
        "follows-cycle.lock": follows_lock(core=["alias"], alias=["core"]),
        "short-rev.lock": json.dumps(core_lock("abc123")),
        "nonhex-rev.lock": json.dumps(core_lock("g" * 40)),
        "uppercase-rev.lock": json.dumps(core_lock("A" * 40)),
        "numeric-rev.lock": json.dumps(core_lock(int("1" * 40))),
        "newline-rev.lock": json.dumps(core_lock("a" * 40 + "\n")),
    }.items():
        path = work_dir / name
        path.write_text(contents, encoding="utf-8")
        yield path


def verify_publish_state_machine(
    work_dir: Path, publish_bin: Path, real_oci_dir: Path | None
) -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import publish as publish_mod

    if real_oci_dir is not None:
        real_digests = publish_mod.parse_local_oci_digests(real_oci_dir.resolve())
        assert set(real_digests) == {"latest"}, real_digests

    bare_remote = work_dir / "upstream.git"
    clone_dir = work_dir / "clone"
    bare_remote.mkdir()
    clone_dir.mkdir()
    git_cmd(bare_remote, "init", "--bare", "--quiet", "--initial-branch=master")
    git_cmd(clone_dir, "init", "--quiet", "--initial-branch=master")
    git_cmd(clone_dir, "remote", "add", "origin", str(bare_remote))

    sha1 = commit_synthetic(clone_dir, "rev.txt", "1\n", "commit 1")
    git_cmd(clone_dir, "push", "--quiet", "origin", "master")

    oci_v1 = work_dir / "oci-v1"
    digests_v1 = build_synthetic_oci_layout(oci_v1, commit_sha=sha1, marker="v1")

    oci_dirty = work_dir / "oci-dirty"
    build_synthetic_oci_layout(oci_dirty, commit_sha=sha1, dirty="true", marker="dirty")
    oci_wrong_rev = work_dir / "oci-wrong-rev"
    build_synthetic_oci_layout(
        oci_wrong_rev, commit_sha="0" * 40, dirty="false", marker="wrong-rev"
    )
    latest = json.loads((oci_v1 / "index.json").read_text(encoding="utf-8"))[
        "manifests"
    ][0]
    oci_duplicate = shutil.copytree(oci_v1, work_dir / "oci-duplicate")
    write_oci_index(oci_duplicate, [latest, latest])
    oci_multi = shutil.copytree(oci_v1, work_dir / "oci-multi")
    other = write_synthetic_manifest(oci_multi, commit_sha=sha1, marker="other")
    del other["annotations"]
    write_oci_index(oci_multi, [latest, other])

    with local_oci_registry(work_dir) as registry_addr:
        repo_name = "hellodword/devcontainers-dev"
        summary_md = work_dir / "summary-1.md"
        repo_lock = REPO_ROOT / "flake.lock"
        target_args = [
            "--registry",
            registry_addr,
            "--repository",
            repo_name,
            "--commit-sha",
            sha1,
            "--git-remote",
            str(bare_remote),
            "--tls-verify",
            "false",
        ]

        # 0. Reject invalid local layouts before any registry request.
        registry_log = work_dir / "registry.log"
        log_offset = registry_log.stat().st_size
        for layout, error in (
            (oci_dirty, "Refusing to publish dirty OCI build"),
            (oci_wrong_rev, "org.opencontainers.image.revision"),
            (oci_duplicate, "Duplicate latest manifest descriptor"),
            (oci_multi, "Expected a single manifest digest"),
        ):
            rejected = subprocess.run(
                [
                    str(publish_bin),
                    "--oci-dir",
                    str(layout),
                    *target_args,
                    "--flake-lock",
                    str(repo_lock),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            assert rejected.returncode == 2 and error in rejected.stderr, (
                layout,
                rejected,
            )
            assert b"/v2/" not in registry_log.read_bytes()[log_offset:], layout

        lock_data = json.loads(repo_lock.read_text(encoding="utf-8"))
        locked_core_sha = lock_data["nodes"][
            lock_data["nodes"][lock_data.get("root", "root")]["inputs"]["core"]
        ]["locked"]["rev"]
        drifted_action_sha = ("b" if locked_core_sha[0] != "b" else "c") * 40
        publish_args = ["--oci-dir", str(oci_v1), *target_args]
        rejected_pins = [
            (path, locked_core_sha, "valid locked core revision")
            for path in invalid_core_locks(work_dir)
        ]
        rejected_pins.append(
            (repo_lock, drifted_action_sha, "does not match locked core commit")
        )
        for lock, action_sha, error in rejected_pins:
            rejected = subprocess.run(
                [
                    str(publish_bin),
                    *publish_args,
                    "--flake-lock",
                    str(lock),
                    "--action-sha",
                    action_sha,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            assert rejected.returncode == 2 and error in rejected.stderr, (
                lock,
                rejected,
            )

        # 1. Initial publish & exact digest preservation across :sha-<commit> and :latest.
        res1 = run_publish_cli(
            publish_bin,
            [
                *publish_args,
                "--flake-lock",
                str(repo_lock),
                "--action-sha",
                locked_core_sha,
            ],
            env=os.environ | {"GITHUB_STEP_SUMMARY": str(summary_md)},
        )
        assert res1["coreSha"] == locked_core_sha, res1
        assert res1["actionSha"] == locked_core_sha, res1
        assert b"/v2/" in registry_log.read_bytes()[log_offset:], (
            "Missing registry access log"
        )
        for tag in (f"sha-{sha1}", "latest"):
            assert res1["tags"][tag]["status"] == "published", res1
            assert (
                skopeo_raw_digest(f"{registry_addr}/{repo_name}:{tag}")
                == digests_v1["latest"]
            )
        summary_text = summary_md.read_text(encoding="utf-8")
        assert (
            f"docker pull {registry_addr}/{repo_name}@{digests_v1['latest']}"
            in summary_text
        )
        assert res1["coreSha"] in summary_text

        # 2. Idempotent rerun on same commit -> immutable tag reused, digest unchanged.
        res2 = run_publish_cli(
            publish_bin,
            [*publish_args, "--flake-lock", str(work_dir / "missing.lock")],
        )
        assert res2["coreSha"] == "unknown" and res2["actionSha"] == "", res2
        assert res2["tags"][f"sha-{sha1}"]["status"] == "reused", res2
        assert res2["tags"]["latest"]["status"] == "published", res2

        # 3. Interrupted release recovery: pre-seed only sha-<sha1>, rerun completes :latest.
        recovery_repo = "hellodword/devcontainers-recovery"
        subprocess.run(
            [
                "skopeo",
                "--insecure-policy",
                "copy",
                "--preserve-digests",
                "--dest-tls-verify=false",
                f"oci:{oci_v1}:latest",
                f"docker://{registry_addr}/{recovery_repo}:sha-{sha1}",
            ],
            check=True,
            timeout=60,
        )
        res_rec = run_publish_cli(
            publish_bin,
            [
                "--oci-dir",
                str(oci_v1),
                "--registry",
                registry_addr,
                "--repository",
                recovery_repo,
                "--commit-sha",
                sha1,
                "--git-remote",
                str(bare_remote),
                "--flake-lock",
                str(REPO_ROOT / "flake.lock"),
                "--tls-verify",
                "false",
            ],
        )
        assert res_rec["tags"][f"sha-{sha1}"]["status"] == "reused", res_rec
        assert res_rec["tags"]["latest"]["status"] == "published", res_rec
        assert (
            skopeo_raw_digest(f"{registry_addr}/{recovery_repo}:latest")
            == digests_v1["latest"]
        )

        # 4. Digest conflict protection: pre-seed sha-<sha2> with v1 digest, attempt to publish v2 -> abort.
        sha2 = commit_synthetic(clone_dir, "rev.txt", "2\n", "commit 2")
        git_cmd(clone_dir, "push", "--quiet", "origin", "master")
        oci_v2 = work_dir / "oci-v2"
        digests_v2 = build_synthetic_oci_layout(oci_v2, commit_sha=sha2, marker="v2")
        assert digests_v1["latest"] != digests_v2["latest"]
        subprocess.run(
            [
                "skopeo",
                "--insecure-policy",
                "copy",
                "--preserve-digests",
                "--dest-tls-verify=false",
                f"oci:{oci_v1}:latest",
                f"docker://{registry_addr}/{repo_name}:sha-{sha2}",
            ],
            check=True,
            timeout=60,
        )
        conflict = subprocess.run(
            [
                str(publish_bin),
                "--oci-dir",
                str(oci_v2),
                "--registry",
                registry_addr,
                "--repository",
                repo_name,
                "--commit-sha",
                sha2,
                "--git-remote",
                str(bare_remote),
                "--flake-lock",
                str(REPO_ROOT / "flake.lock"),
                "--tls-verify",
                "false",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert conflict.returncode != 0, (
            "Expected non-zero exit on immutable tag digest conflict"
        )
        assert "Digest conflict" in conflict.stderr, conflict.stderr
        assert (
            skopeo_raw_digest(f"{registry_addr}/{repo_name}:sha-{sha2}")
            == digests_v1["latest"]
        )

        # 5. Remote master already advanced -> publish sha-<sha_old>, skip floating :latest.
        sha_old = commit_synthetic(clone_dir, "rev.txt", "3-old\n", "commit 3 old")
        sha_new = commit_synthetic(clone_dir, "rev.txt", "4-new\n", "commit 4 new")
        git_cmd(clone_dir, "push", "--quiet", "origin", "master")
        assert git_cmd(bare_remote, "rev-parse", "refs/heads/master") == sha_new
        oci_old = work_dir / "oci-old"
        build_synthetic_oci_layout(oci_old, commit_sha=sha_old, marker="v3-old")

        res_stale = run_publish_cli(
            publish_bin,
            [
                "--oci-dir",
                str(oci_old),
                "--registry",
                registry_addr,
                "--repository",
                repo_name,
                "--commit-sha",
                sha_old,
                "--git-remote",
                str(bare_remote),
                "--flake-lock",
                str(REPO_ROOT / "flake.lock"),
                "--tls-verify",
                "false",
            ],
        )
        assert res_stale["tags"][f"sha-{sha_old}"]["status"] == "published", res_stale
        assert res_stale["tags"]["latest"]["status"] == "skipped", res_stale
        assert (
            skopeo_raw_digest(f"{registry_addr}/{repo_name}:latest")
            == digests_v1["latest"]
        )


def verify_authenticated_skopeo_login_and_publish(
    work_dir: Path, publish_bin: Path
) -> None:
    htpasswd_entry = (
        "ci-actor:$2b$05$7/jFoEubo.eVjJ8ADU10iOl5dFwtfGLFyR0vBDf5km9KoEUVdGJ42"
    )
    bare_remote = work_dir / "auth-upstream.git"
    clone_dir = work_dir / "auth-clone"
    bare_remote.mkdir()
    clone_dir.mkdir()
    git_cmd(bare_remote, "init", "--bare", "--quiet", "--initial-branch=master")
    git_cmd(clone_dir, "init", "--quiet", "--initial-branch=master")
    git_cmd(clone_dir, "remote", "add", "origin", str(bare_remote))
    sha = commit_synthetic(clone_dir, "rev.txt", "auth\n", "auth commit")
    git_cmd(clone_dir, "push", "--quiet", "origin", "master")

    oci_auth = work_dir / "oci-auth"
    digests = build_synthetic_oci_layout(oci_auth, commit_sha=sha, marker="auth-v1")

    with local_oci_registry(
        work_dir / "auth-reg", htpasswd_line=htpasswd_entry
    ) as auth_reg:
        unauth_res = subprocess.run(
            [
                str(publish_bin),
                "--oci-dir",
                str(oci_auth),
                "--registry",
                auth_reg,
                "--repository",
                "hellodword/devcontainers-dev",
                "--commit-sha",
                sha,
                "--expected-master-ref",
                "refs/heads/master",
                "--git-remote",
                str(bare_remote),
                "--tls-verify",
                "false",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert unauth_res.returncode != 0, (
            "Unauthenticated publish unexpectedly succeeded"
        )

        manifest_file = work_dir / "manifest.json"
        manifest_file.write_text(
            json.dumps(
                {
                    "groups": [
                        {
                            "name": "build",
                            "entries": [{"name": "oci", "outputs": [str(oci_auth)]}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        auth_env = os.environ | {
            "GITHUB_ACTOR": "ci-actor",
            "GITHUB_TOKEN": "ci-secret-token",
        }
        preflight_proc = subprocess.run(
            [
                str(publish_bin),
                "--registry",
                auth_reg,
                "--tls-verify",
                "false",
                "--login-env",
                "--preflight-only",
            ],
            env=auth_env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert json.loads(preflight_proc.stdout) == {
            "preflight": "ok",
            "registry": auth_reg,
        }, preflight_proc.stdout

        repo_lock = REPO_ROOT / "flake.lock"
        lock_data = json.loads(repo_lock.read_text(encoding="utf-8"))
        locked_core_sha = lock_data["nodes"][
            lock_data["nodes"][lock_data.get("root", "root")]["inputs"]["core"]
        ]["locked"]["rev"]
        drifted_action_sha = ("b" if locked_core_sha[0] != "b" else "c") * 40

        preflight_matched = subprocess.run(
            [
                str(publish_bin),
                "--registry",
                auth_reg,
                "--tls-verify",
                "false",
                "--login-env",
                "--flake-lock",
                str(repo_lock),
                "--action-sha",
                locked_core_sha,
                "--preflight-only",
            ],
            env=auth_env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert json.loads(preflight_matched.stdout) == {
            "actionSha": locked_core_sha,
            "coreSha": locked_core_sha,
            "preflight": "ok",
            "registry": auth_reg,
        }, preflight_matched.stdout

        preflight_mismatch = subprocess.run(
            [
                str(publish_bin),
                "--registry",
                auth_reg,
                "--tls-verify",
                "false",
                "--login-env",
                "--flake-lock",
                str(repo_lock),
                "--action-sha",
                drifted_action_sha,
                "--preflight-only",
            ],
            env=auth_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert preflight_mismatch.returncode == 2, preflight_mismatch
        assert "does not match locked core commit" in preflight_mismatch.stderr, (
            preflight_mismatch.stderr
        )

        auth_proc = subprocess.run(
            [
                str(publish_bin),
                "--manifest",
                str(manifest_file),
                "--login-env",
                "--registry",
                auth_reg,
                "--repository",
                "hellodword/devcontainers-dev",
                "--commit-sha",
                sha,
                "--expected-master-ref",
                "refs/heads/master",
                "--git-remote",
                str(bare_remote),
                "--tls-verify",
                "false",
            ],
            env=auth_env,
            check=True,
            capture_output=True,
            text=True,
        )
        receipt = json.loads(auth_proc.stdout.strip().splitlines()[-1])
        assert receipt["tags"]["latest"]["digest"] == digests["latest"], receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--publish-bin",
        type=Path,
        required=True,
        help="Path to the built publish-devcontainers executable",
    )
    parser.add_argument(
        "--oci-dir",
        type=Path,
        default=None,
        help="Optional built packages.oci directory to cross-check index.json digest",
    )
    args = parser.parse_args(argv)
    if not args.publish_bin.is_file() or not os.access(args.publish_bin, os.X_OK):
        parser.error(f"--publish-bin is not an executable file: {args.publish_bin}")

    publish_bin = args.publish_bin.resolve()
    with tempfile.TemporaryDirectory(prefix="devcontainers-check-publish-") as tmp:
        work_dir = Path(tmp)
        verify_publish_state_machine(work_dir, publish_bin, args.oci_dir)
        verify_authenticated_skopeo_login_and_publish(work_dir, publish_bin)

    print("CHECK_PUBLISH_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
