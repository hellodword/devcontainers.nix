# Wayland GUI Forwarding, Multi-Tier Nix Caching, and Image Digests

## Native Wayland Forwarding

`ghcr.io/hellodword/devcontainers-dev:latest` supports native Wayland client rendering against a host Wayland compositor (such as Sway) without X11 forwarding overhead.

### Host Configuration

Enable Wayland socket forwarding in the host user's VS Code `settings.json`:

```json
{
  "dev.containers.mountWaylandSocket": true
}
```

For standalone `docker run` invocations on a host where `uid = 1000` runs a Wayland compositor at `/run/user/1000/wayland-1`, bind-mount the socket and pass `WAYLAND_DISPLAY`:

```bash
docker run --rm -it \
  -e WAYLAND_DISPLAY=wayland-1 \
  -v /run/user/1000/wayland-1:/run/user/1000/wayland-1 \
  ghcr.io/hellodword/devcontainers-dev:latest
```

### Container Discovery and Diagnostics

During container startup and the `postStart` lifecycle phase (`devcontainer-task-runner run postStart`, task key `devcontainer-tasks`), `devcontainer-gui-env refresh` scans `WAYLAND_DISPLAY`, `/run/user/<uid>`, `/tmp/user/<uid>`, and `/tmp` for valid Wayland sockets and writes `/run/user/<uid>/devcontainer-gui-env.sh` (`WAYLAND_DISPLAY` when a valid socket is discovered, `XDG_SESSION_TYPE=wayland`, `GDK_BACKEND=wayland,x11`, `QT_QPA_PLATFORM=wayland;xcb`, `SDL_VIDEODRIVER=wayland`, `CLUTTER_BACKEND=wayland`, `MOZ_ENABLE_WAYLAND=1`, `NIXOS_OZONE_WL=1`). `devcontainer-entrypoint` holds an exclusive `flock` readiness lock (`~/.local/state/devcontainer/.init.lock`) across initial XDG, machine-id, timezone, Nix cache, and GUI environment setup, so `devcontainer-task-runner` lifecycle hooks wait until initialization finishes before running `postCreate` or `postStart`. Interactive and login shells source the GUI fragment automatically.

Inspect active GUI forwarding inside the container:

```bash
devcontainer-gui-env status
wayland-info
```

Set `DEVCONTAINER_GUI_ENV=0` to disable automatic GUI environment export, or `DEVCONTAINER_GUI_BACKEND=wayland|x11|auto` to select a specific backend.

---

## Three-Tier Nix Cache Architecture

`/etc/nix/nix.conf` sets `sandbox = false` for single-user builds and `require-sigs = true` for signature verification. It configures the public substituters (`cache.nixos.org`, `nix-community.cachix.org`, `cache.numtide.com`) and trusts their signing keys along with these two project keys.

- `nixos-config-1:NfExPInFgDi/deX689T1M10hEORDGSZYRUapJMRbWM8=` (`ghcr.io/hellodword/nixos-config-cache`)
- `devcontainers-nix-1:Ypa0RlvJA7bRD/K3rdZLyiNMSt4AEgxACAUIrJZ5KD4=` (`ghcr.io/hellodword/devcontainers-nix-cache`)

It ends with an optional include directive:

```ini
!include /home/vscode/.local/state/devcontainer/nix-local-cache.conf
```

At container startup (`devcontainer-entrypoint`) and on `postStart` (`devcontainer-runtime refresh-local-cache`), the runtime composes up to three cache tiers without mounting or mutating the host's `/nix/store`:

1. **Tier 1 — Pre-baked image `/nix/store` layers (`OverlayFS` `lowerdir`)**: Shared across all running containers on the host with zero extra disk usage.
2. **Tier 2 — Host `/nix/store` read-only HTTP exporter (`http://<addr>?trusted=1&priority=20`)**:
   - Enabled when `DEVCONTAINER_HOST_STORE_CACHE_ADDR` is explicitly provided; performs a concurrent `100ms` HTTP `GET /nix-cache-info` check and activates the substituter (`trusted=1&priority=20`) only when the endpoint returns HTTP `200` with `StoreDir: /nix/store`.
   - Streams store paths already present on the host over the container bridge into the container's ephemeral `upperdir` (reclaimed automatically when `--rm` containers exit) while keeping the host store strictly read-only and avoiding VFS mount shadowing or live host SQLite `immutable=1` lock conflicts.
3. **Tier 3 — Host `ncps` shared binary cache & signed single-path publisher (`http://<addr>?priority=30`)**:
   - Enabled when `DEVCONTAINER_SHARED_CACHE_ADDR` and a valid 32-byte `DEVCONTAINER_SHARED_CACHE_PUBKEY` are provided and the concurrent `100ms` `/nix-cache-info` probe succeeds.
   - Configured without `trusted=1`, preserving `require-sigs = true` verification against `extra-trusted-public-keys` for both upstream proxy hits (`oranc` loopback GHCR proxy and public HTTPS caches) and container-uploaded artifacts.
   - When `/run/devcontainer-nix-upload.key` is bind-mounted read-only as a regular file containing a valid 64-byte Nix Ed25519 secret key, the runtime wires `post-build-hook` (`devcontainer-nix-post-build`). For locally produced substitutable outputs without upstream signatures, the hook checks `HEAD /<StoreHash>.narinfo`. On a cache miss, it runs `nix store sign`, reads the signature from `nix path-info`, and compresses the NAR with `nix store dump-path | zstd`. It uploads `PUT /upload/nar/<FileHash>.nar.zst` followed by `PUT /upload/<StoreHash>.narinfo`.
   - When no non-loopback interface is present, `nix-local-cache.conf` overrides `substituters` directly with the reachable local HTTP tiers so isolated bridge setups never stall on unreachable public HTTPS caches.

The generated `nix-local-cache.conf` sets `fallback = true` so Nix can build from source if fetching a substitute fails. Cache transfers use Nix's default 15-second connection timeout and up to five attempts per transfer.

When neither host endpoint variable is passed (or neither probe responds within `100ms`), `nix-local-cache.conf` is absent so Nix uses the public signed substituters with zero network probe overhead.

### NixOS Host Bridge Cache Endpoints (`harmonia` + `ncps`)

Expose the NixOS host `/nix/store` read-only on `172.17.0.1:37516` (`harmonia`, never configured as an `ncps` upstream) and the shared LRU binary cache on `172.17.0.1:37517` (`ncps`, proxying host-loopback `oranc` on `127.0.0.1:37515` and public caches while verifying signed container `PUT /upload` writes):

```nix
{
  services.harmonia.cache = {
    enable = true;
    settings.bind = "172.17.0.1:37516";
  };
  systemd.sockets.harmonia.socketConfig.FreeBind = true;
}
```

> **Explicit trust boundary**: `DEVCONTAINER_HOST_STORE_CACHE_ADDR` grants `trusted=1` to the specified Harmonia endpoint and exposes host `/nix/store` paths to that container, whereas `DEVCONTAINER_SHARED_CACHE_ADDR` remains untrusted and enforces `require-sigs = true`.

### Cache Environment and Credential Controls

| Surface / Variable                   | Default   | Description                                                                                                      |
| ------------------------------------ | --------- | ---------------------------------------------------------------------------------------------------------------- |
| `DEVCONTAINER_HOST_STORE_CACHE_ADDR` | _(unset)_ | Explicit host read-only store HTTP endpoint (`host:port`); verified via `/nix-cache-info` (`trusted=1`)          |
| `DEVCONTAINER_SHARED_CACHE_ADDR`     | _(unset)_ | Explicit host `ncps` HTTP endpoint (`host:port`); verified via `/nix-cache-info` (`priority=30`, signature-checked) |
| `DEVCONTAINER_SHARED_CACHE_PUBKEY`   | _(unset)_ | Required 32-byte Nix Ed25519 public key (`name:base64`) paired with `DEVCONTAINER_SHARED_CACHE_ADDR`             |
| `/run/devcontainer-nix-upload.key`   | _(absent)_ | Optional read-only 64-byte Nix Ed25519 upload secret key mount enabling signed `post-build-hook` `PUT /upload`   |
| `DEVCONTAINER_NIX_CACHE_DEBUG`       | `0`       | Set `1` to log `post-build-hook` diagnostics to `stderr`                                                         |

### Cache Reclamation CLI (`devcontainer-runtime prune-caches`)

`devcontainer-runtime prune-caches` reads its bundled runtime `cache-layout.json` (matching [`data/cache-layout.json`](../data/cache-layout.json), overridable via `--cache-layout`) inside an isolated `--rm --network none --entrypoint /usr/bin/devcontainer-runtime` container to reclaim expired and over-quota entries across all 19 declared tool-cache pools (see [docs/security-and-sharing.md](security-and-sharing.md)):

```bash
image="ghcr.io/hellodword/devcontainers-dev:latest"
inspect_json="$(docker image inspect "$image")"
image_id="$(jq -er '.[0].Id' <<<"$inspect_json")"
layout_json="$(jq -er '.[0].Config.Labels["devcontainers.nix.cache-layout"]' <<<"$inspect_json")"

cache_root="$HOME/.local/state/devcontainers/cache"
mount_args=()
while IFS=$'\t' read -r id target mode; do
  install -d -m "$mode" "$cache_root/$id"
  mount_args+=(-v "$cache_root/$id:$target")
done < <(jq -r '.mounts[] | [.id, .target, .mode] | @tsv' <<<"$layout_json")

docker run --rm --pull=never --network none \
  --entrypoint /usr/bin/devcontainer-runtime \
  "${mount_args[@]}" \
  "$image_id" \
  prune-caches --idle
```

Supported flags: `--cache-layout`, `--target-override ID=PATH`, `--max-age-days`, `--pool-max-bytes`, `--grace-seconds` (`600`), `--idle`, and `--dry-run`. Online invocations (without `--idle`) perform only non-disruptive expired `npm/_logs` cleanup respecting `--grace-seconds` and skip active toolchain mutations; full age sweeps, `uv cache prune`, and quota resets require `--idle`.

### Host Client Cache Setup (`nix run .#nix-cache`)

Configure a host Nix client to trust and read the dual GHCR binary caches through a host-loopback `oranc` proxy (`127.0.0.1:37515`, never exposed on Docker bridges):

```bash
# Print configuration fragments
nix run .#nix-cache -- print
nix run .#nix-cache -- print --public-only
nix run .#nix-cache -- print --ci

# Install managed block into ~/.config/nix/nix.conf
nix run .#nix-cache -- install
```

To pull private-tier cache artifacts on the host through `127.0.0.1:37515`, configure `netrc-file` on the host Nix daemon (`0600 root:root`, never mounted into containers) using a GitHub **Personal access token (classic)** (`ghp_...`) generated under **Settings → Developer settings → Personal access tokens → Tokens (classic)** with **only** the `read:packages` scope selected (`write:packages` and `repo` unselected; fine-grained PATs are not supported by GHCR):

```text
machine 127.0.0.1
login hellodword
password ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

---

## OCI Layers and Digest Preservation

`nix build .#oci` produces a `zstd`-compressed OCI Image Layout. Its `index.json` targets a unique `latest` descriptor with a single manifest digest, and the build checks a `45..95` layer budget.

Store domains with size-based splitting place paths of at least `32 MiB` in dedicated layers and hash smaller paths into deterministic `pname` buckets. Independently updated CLI packages have dedicated leaf layers. Domains share store paths through lower layers, and restricted packages sit above the redistributable store layers. [Layer definitions](../nix/layers.nix)

The top layer contains `/usr`, `/etc`, user and cache directories owned by `1000:1000`, `/workspaces` with mode `01777`, and the initialized Nix database and GC roots.

Release publication (`scripts/publish.py`) verifies `org.opencontainers.image.revision == <commit-sha>` and `devcontainers.nix.dirty == "false"` before copying the manifest with `skopeo copy --preserve-digests`, guaranteeing that `:sha-<commit>` and `:latest` share the exact byte-for-byte manifest digest produced during verification.
