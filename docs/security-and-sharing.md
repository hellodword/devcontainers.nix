# Host Security Boundaries, Declarative Cache Contract, and Idle Reclamation

## Threat Model and Trust Boundaries

`devcontainers.nix` targets high-autonomy coding workflows where processes inside the container compile arbitrary project code, execute build scripts, install user-scoped packages, and run tests:

1. **The container interior is untrusted.** Standard unprivileged Docker containers run without nested user or mount namespaces. The image sets `sandbox = false`, so Nix builds run directly in the container with the same `vscode` permissions (`1000:1000`) as coding agents.
2. **Shared writable mounts merge inter-container trust**: Mounting shared writable toolchain pools (`CARGO_HOME` including `$CARGO_HOME/bin` on `PATH`, `GRADLE_USER_HOME`, `CCACHE_DIR`), shared host coding-agent directories, or the shared `trusted=1` local Nix binary cache (`/var/cache/devcontainer-nix`) places concurrent containers in one single-user workstation trust domain.
3. **The host OS is the hard security boundary**: Compromised processes inside a container must not read unauthorized host files, invoke host control planes, or achieve **boomerang execution**—writing files into a mounted directory that a host process later parses, sources, or executes.

Evaluate every writable bind mount with a single question: **does any process running directly on the host parse, source, or execute files from this path?**

---

## Workspace Mounts, Standalone `docker run`, and Runtime Hardening

### Delayed Host Execution in Shared Workspaces

When bind-mounting a host Git checkout read-write (`-v "$PWD:/workspaces/${PWD##*/}"`), processes inside the container can modify repository metadata that host tools later evaluate:

- **Git configuration and hooks**: `.git/config` directives (`core.fsmonitor`, `core.sshCommand`, `diff.*.textconv`, `filter.*.clean`, `filter.*.smudge`) and `.git/hooks/*` execute commands as the host user when running `git status`, `git diff`, or `git commit` on the host.
- **Host environment loaders**: `.envrc` (`direnv`) and host-side shell hooks execute on the host if approved there.
- **`.devcontainer` and `.devcontainer.json` lifecycle hooks**: Dev Container `initializeCommand` executes on the host. While `devcontainer.metadata` mounts `.devcontainer` read-only for Dev Container clients, standalone `docker run` ignores image metadata labels. Protect both `.devcontainer` and root-level `.devcontainer.json` explicitly as `:ro` bind mounts whenever present, and reject symlinked paths whose physical target resolves outside the workspace:

```bash
-v "$PWD/.devcontainer:/workspaces/${PWD##*/}/.devcontainer:ro"
-v "$PWD/.devcontainer.json:/workspaces/${PWD##*/}/.devcontainer.json:ro"
```

For untrusted third-party repositories, use a dedicated container clone rather than sharing an active host checkout.

### Nested Read-Only Mount Stubs Inside a Workspace

In Linux VFS, bind-mounting a file or directory onto a target path requires an existing mountpoint inode at that target. Conditionally append workspace-level `:ro` mounts (such as `.devcontainer`, `.devcontainer.json`, `AGENTS.md`, or `.agents`) in a launch wrapper only when the corresponding path already exists in `$PWD` and is not a symlink resolving outside the workspace, so the Docker daemon never creates `root:root` stub files in the host working tree.

### Capability Sockets and Kernel Surface Reduction

- **Never mount raw host management sockets for routine development**: `/var/run/docker.sock` and `/nix/var/nix/daemon-socket/socket` are RPC capability endpoints; `:ro` on a Unix socket node does not restrict `connect()` RPCs.
- **Drop unused Linux capabilities and privilege escalation bits**: Because the image runs strictly as non-root `vscode` (`1000:1000`) with zero setuid binaries, standalone `docker run` sessions can add:
  ```bash
  --cap-drop=ALL --security-opt=no-new-privileges:true
  ```
- **Userspace kernel sandboxing (`gVisor`)**: The image supports `--runtime=runsc` (including single-user `nix build` and `nix develop`) to reduce direct host kernel syscall exposure.

---

## Choosing where to run development checks

### Chromium

Wayland forwarding handles display access. Chromium also needs a working sandbox. Check whether `unshare --user --map-root-user true` succeeds as the development user. Runtime policy can deny namespace creation even when the host kernel supports it. The alternative SUID helper needs root ownership, mode `4755` and permission to gain privileges. The image ships no setuid binaries, and `no-new-privileges` blocks that mechanism.

Run sandbox-dependent checks in a guest prepared for the browser. If a project explicitly allows `--no-sandbox` for an isolated development test, use only trusted synthetic inputs and record that limitation. Keep the real browser and exercise its normal sandbox for acceptance.

### Nix and KVM

Run `nix build --no-link .#oci` with the [single-user configuration](gui-and-cache.md#four-tier-nix-cache-architecture). Check `nix config show sandbox` if a build fails while creating a nested namespace. Forcing sandboxing inside a restricted container can fail before the builder starts. Use a sandbox-capable builder when that isolation is required.

Local VM tests need a usable `/dev/kvm` on the machine running QEMU. Check read and write access there. Without local KVM, run `nix run .#verify -- --skip-vms` locally and submit the locked `vm-containers` and `vm-editor` checks to a KVM executor through VM Test MCP. Both tests require acceleration and each configures 4 vCPUs, 8 GiB RAM and a 16 GiB disk. Allow additional space for the Nix store and test outputs.

### Git signing

Inspect the effective settings inside the checkout with `git config --show-origin --show-scope --get-regexp '^(commit\.gpgsign|user\.signingkey|gpg\..*)$'`. A mounted repository can enable signing through `.git/config` while the selected signing program, key or agent is unavailable in the container. Check the configured backend, for example `gpg --list-secret-keys` for OpenPGP or `ssh-add -l` for an SSH agent. Keep private keys out of the image. Where local policy permits an unsigned commit, `git commit --no-gpg-sign` applies to that invocation and leaves repository settings intact.

### Host DNS and FakeIP

Hosts using FakeIP can return addresses in `198.18.0.0/15` and transparently proxy connections to the original destination. Compare `getent ahostsv4 NAME` with an actual application request by name. Applications that reject non-public destinations may stop before connecting.

For those applications, create a separate VM Test MCP lab with `lab_create(egress="host-real", …)` on a host with the real-address DNS listener. This preserves host DNS routing and logging while returning real addresses for destination checks. Keep the application's address restrictions enabled. The default `host` mode follows host resolution, including FakeIP. The mode is fixed at creation. Use `network_set(internet=false, …)` or `network_set(internet=true, …)` to suspend or resume public access while retaining the LAN and published endpoints.

---

## Declarative Cache Contract (`data/cache-layout.json`)

`devcontainers.nix` keeps `/home/vscode/.cache` container-private so cross-project bytecode and typecheck caches, executable shims, and single-container SQLite databases never mix across containers. It declares per-tool cache pools, mount targets, and rules for concurrency and reclamation in [`data/cache-layout.json`](../data/cache-layout.json).

### Consuming the Contract

The identical JSON document (`{ "mounts": [ ... ] }`) is exposed across three surfaces so host launchers and container tools work offline and online without duplicating paths:

1. **OCI image label (offline-first, version-locked to the local image)**:
   ```bash
   docker image inspect --format '{{ index .Config.Labels "devcontainers.nix.cache-layout" }}' \
     ghcr.io/hellodword/devcontainers-dev:latest
   ```
2. **Bundled runtime configuration**: packaged inside the internal runtime library and read directly by `devcontainer-runtime prune-caches` (overridable via `--cache-layout`).
3. **Git repository file**: `https://raw.githubusercontent.com/hellodword/devcontainers.nix/master/data/cache-layout.json`.

All target directories and their `/home/vscode/...` intermediate parent directories are pre-created in the image as `1000:1000`, preventing Docker from initializing missing parent paths as `root:root` when mounting individual cache subdirectories.

### Shared Cache Pools and Concurrency Boundaries

Nix verifies signatures for public caches and the `oranc` proxy (`require-sigs = true`). It explicitly trusts the mounted Nix cache and the optional host store exporter (`trusted=1`). With `fallback = true` in the runtime cache configuration, a failed substitute download can trigger a local build as `vscode`.

Each entry in `data/cache-layout.json` maps `~/.local/state/devcontainers/cache/<id>` on the host to `target` inside the container:

| Pool ID            | Container Path (`target`)              | Environment Variable         | Concurrency & Reclamation Notes                                                                                        |
| ------------------ | -------------------------------------- | ---------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `nix`              | `/var/cache/devcontainer-nix`          | _(fixed mount path)_         | Lock-free `O_EXCL` + `os.link` (`runc` & `runsc` safe); two-phase tombstone GC (`30d` / `32 GiB`, `600s` grace)        |
| `ccache`           | `/home/vscode/.cache/ccache`           | `CCACHE_DIR`                 | Atomic rename sharded CAS (`CCACHE_MAXSIZE=20G` self-managed LRU; `100 GiB` idle ceiling)                              |
| `cargo`            | `/home/vscode/.local/share/cargo`      | `CARGO_HOME`                 | Serialized via `.package-cache` `flock`; `--idle` sweeps `>30d` unpacked trees and trims `registry/cache > 20 GiB`     |
| `go-build`         | `/home/vscode/.cache/go-build`         | `GOCACHE`                    | `fcntl`-locked ActionID cache; Go self-trims `>5d` entries (`20 GiB` idle reset)                                       |
| `go-mod`           | `/home/vscode/.cache/go/pkg/mod`       | `GOMODCACHE`                 | Per-module `.lock` + `0555` trees; `--idle > 20 GiB` safely unlocks and clears                                         |
| `uv`               | `/home/vscode/.cache/uv`               | `UV_CACHE_DIR`               | Multi-process safe (`UV_LINK_MODE=copy`); runs `uv cache prune --ci --no-config --offline` + `20 GiB` idle reset       |
| `pip`              | `/home/vscode/.cache/pip`              | `PIP_CACHE_DIR`              | HTTP/wheel cache; `--idle` removes `>30d` files + `20 GiB` reset                                                       |
| `pnpm-store`       | `/home/vscode/.cache/pnpm/store`       | `PNPM_CONFIG_STORE_DIR`      | CAS (`PNPM_CONFIG_PACKAGE_IMPORT_METHOD=copy`); `20 GiB` idle reset (never run `pnpm store prune` in `copy` mode)      |
| `npm`              | `/home/vscode/.cache/npm`              | `NPM_CONFIG_CACHE`           | `cacache` atomic writes; cleans `>30d` `_logs` online + `20 GiB` idle reset                                            |
| `yarn`             | `/home/vscode/.cache/yarn`             | `YARN_CACHE_FOLDER`          | Archive cache; `20 GiB` idle reset                                                                                     |
| `node-gyp`         | `/home/vscode/.cache/node-gyp`         | _(native `$XDG_CACHE_HOME`)_ | Node/Electron C++ header tarballs; `--idle` cleans `>60d` files + `5 GiB` reset                                        |
| `pub`              | `/home/vscode/.cache/pub`              | `PUB_CACHE`                  | Dart / Flutter package cache; `20 GiB` idle reset                                                                      |
| `gradle`           | `/home/vscode/.cache/gradle`           | `GRADLE_USER_HOME`           | Sequential container reuse safe; **do not run two Gradle builds simultaneously** across containers (`30 GiB` idle cap) |
| `electron`         | `/home/vscode/.cache/electron`         | `ELECTRON_CACHE`             | `@electron/get` release zips; `--idle` cleans `>60d` files + `20 GiB` reset                                            |
| `electron-builder` | `/home/vscode/.cache/electron-builder` | `ELECTRON_BUILDER_CACHE`     | Packaging tool bundles; `--idle` cleans `>60d` files + `10 GiB` reset                                                  |
| `playwright`       | `/home/vscode/.cache/ms-playwright`    | _(native `$XDG_CACHE_HOME`)_ | Browser revisions; `--idle` cleans `>60d` files + `20 GiB` reset                                                       |
| `chromium-git`     | `/home/vscode/.cache/chromium-git`     | `GIT_CACHE_PATH`             | `depot_tools` bare Git `.pack` mirrors; `manual` size reporting only (never auto-deletes individual pack files)        |
| `cipd`             | `/home/vscode/.cache/cipd`             | `CIPD_CACHE_DIR`             | `depot_tools` CIPD CAS cache; `40 GiB` idle reset                                                                      |
| `vpython`          | `/home/vscode/.cache/vpython`          | `VPYTHON_VIRTUALENV_ROOT`    | `depot_tools` virtualenv cache; `vpython3` self-prunes + `10 GiB` idle reset                                           |
| `siso`             | `/home/vscode/.cache/siso`             | `SISO_CACHE_DIR`             | Chromium Siso local CAS (`-local_cache_enable`); `--idle` cleans `>30d` files + `80 GiB` reset                         |

> **Filesystem snapshots and backups**: Exclude `~/.local/state/devcontainers/cache` from copy-on-write snapshots and backup jobs so evicted cache blocks are freed immediately.

### Advisory File Locks: `runc` vs `gVisor` (`runsc`)

Under `runc`, `flock(2)` and `fcntl` record locks operate on shared host kernel inodes and synchronize concurrent containers. Under `gVisor` (`--runtime=runsc`), advisory file locks remain local to each sandbox's Sentry kernel; mount language caches `:ro` when fanning out parallel `runsc` workers, while `/var/cache/devcontainer-nix` (`O_CREAT | O_EXCL` + `os.link`) remains race-free across concurrent `runc` and `runsc` writers.

---

## Coding-Agent Configuration Directories

Coding-agent CLIs store credentials, sessions, and configuration across:

- `codex`: `/home/vscode/.codex`
- `agy` / Gemini: `/home/vscode/.gemini`
- `opencode`: `/home/vscode/.config/opencode`, `/home/vscode/.local/share/opencode`, and `/home/vscode/.local/state/opencode`

Choose the host mapping that matches how coding agents are run on the host:

- **Shared host default paths** (`~/.codex`, `~/.gemini`, `~/.config/opencode`, `~/.local/share/opencode`, `~/.local/state/opencode`): Seamless authentication and session continuity between host and `--rm` containers when the host trusts the repositories opened in `devc`.
- **Container-dedicated directories** (`~/.local/state/devcontainers/{codex,gemini,opencode-...}`): Isolates container-modified agent hooks and MCP server definitions when coding agents are also executed directly on the host outside containers.

---

## Scheduled Idle-Time Cache Reclamation

Shared cache directories are writable by untrusted containers and may contain symlinks targeting host paths. **Never run host-side recursive deletion scripts or host package managers directly against container-writable cache directories.**

Run `devcontainer-runtime prune-caches` inside an unprivileged `docker run --rm --network none` container mounting only `~/.local/state/devcontainers/cache/<id>` pools. Inside that container, host home directories do not exist, and `prune-caches` uses `os.lstat` / `O_DIRECTORY | O_NOFOLLOW` throughout so symlinks are unlinked directly without `chmod` or directory traversal.

---

## Host Launcher Integration Contract

Host wrappers launching `ghcr.io/hellodword/devcontainers-dev:latest` directly via `docker run` interact with the image through explicit metadata and environment contracts:

| Boundary                     | Host Launcher Responsibility                                                                                                                                                                                                |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Image pinning                | Inspect the local tag once to resolve `.Id` and `Config.Labels["devcontainers.nix.cache-layout"]`, then invoke `docker run --pull=never` against that immutable image ID                                                    |
| Workspace & `:ro` guards     | Mount the primary repository at `/workspaces/<repo>` (`-w /workspaces/<repo>`) and any additional peer repositories at `/workspaces/<peer>`, rejecting symlinked `.devcontainer` / `.devcontainer.json` paths (verifying physical resolution stays within the workspace) and overlaying `:ro` bind mounts on existing `.devcontainer`, root `.devcontainer.json`, and shared rule paths |
| Cache pools                  | Validate `mounts[]` (`id`, `target` under `/home/vscode/` or `/var/cache/`, octal `mode`) and bind `~/.local/state/devcontainers/cache/<id>:<target>`                                                                       |
| Runtime endpoints & timezone | Pass optional `DEVCONTAINER_LOCAL_CACHE_ADDR`, `DEVCONTAINER_HOST_STORE_CACHE_ADDR` (omitted under `--network=none`), and IANA `TZ`                                                                                         |

Minimal standalone `docker run` invocation:

```bash
image="ghcr.io/hellodword/devcontainers-dev:latest"
inspect_json="$(docker image inspect "$image")"
image_id="$(jq -er '.[0].Id' <<<"$inspect_json")"
layout_json="$(jq -er '.[0].Config.Labels["devcontainers.nix.cache-layout"]' <<<"$inspect_json")"
workdir="$(pwd -P)"
repo_name="$(basename "$workdir")"
state_root="${XDG_STATE_HOME:-$HOME/.local/state}/devcontainers"

ro_mounts=()
for guard in .devcontainer .devcontainer.json; do
  guard_path="$workdir/$guard"
  if [[ -L "$guard_path" ]]; then
    echo "Refusing symlinked workspace guard path: $guard_path" >&2
    exit 1
  fi
  if [[ -e "$guard_path" ]]; then
    resolved_guard="$(realpath -e -- "$guard_path")"
    [[ "$resolved_guard" == "$workdir/$guard" ]] || {
      echo "Workspace guard escapes repository root: $guard_path" >&2
      exit 1
    }
    ro_mounts+=(-v "$resolved_guard:/workspaces/$repo_name/$guard:ro")
  fi
done

cache_mounts=()
while IFS=$'\t' read -r id target mode; do
  install -d -m "$mode" "$state_root/cache/$id"
  cache_mounts+=(-v "$state_root/cache/$id:$target")
done < <(jq -er '.mounts[] | [.id, .target, .mode] | @tsv' <<<"$layout_json")

docker run --rm -it --pull=never --init \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  -v "$workdir:/workspaces/$repo_name" \
  "${ro_mounts[@]}" \
  "${cache_mounts[@]}" \
  -w "/workspaces/$repo_name" \
  "$image_id" \
  bash
```

---

## CI Execution and Binary Cache Trust Boundaries

- **Single-tenant `master` execution**: CI verification and automated flake updates run exclusively on the protected `master` branch without `pull_request` triggers, keeping signing keys and registry credentials scoped to repository-owned commits.
- **Public vs. private GHCR cache tiers**: Redistributable closures publish to `ghcr.io/hellodword/devcontainers-nix-cache`, while non-redistributable packages and assembled OCI image artifacts (`images.image`, `images.oci`) publish to `ghcr.io/hellodword/devcontainers-nix-cache-private`. Because GHCR packages first created from a public repository via `GITHUB_TOKEN` inherit `Public` visibility by default, `devcontainers-nix-cache-private` is switched to **Private** under GitHub **Packages → Package settings** after initial creation (retaining `Write` access for `devcontainers.nix` under **Manage Actions access**), and the CI publisher verifies anonymous pull access is rejected before uploading private-tier store paths.
- **Upstream `llm-agents` binary substitution**: The `llm-agents` flake input retains its own locked `nixpkgs` without `follows` so prebuilt coding-agent binaries substitute directly from `cache.numtide.com`.
