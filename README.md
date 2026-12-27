# devcontainers.nix

Modular Nix/OCI development container image (`ghcr.io/hellodword/devcontainers-dev:latest`) for VS Code Dev Containers and standalone `docker run` sessions.

## Capabilities

| Aspect                            | Configuration                                                                                                  |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| Default user & workdir            | `vscode` (`1000:1000`), `/workspaces` (`01777`)                                                                |
| Entrypoint & supervisor           | `/usr/bin/devcontainer-entrypoint` (`tini -g`)                                                                 |
| CLI tools in `/usr/bin`          | Shell, VCS, networking, containers, and Nix. See [Maintaining built-in CLI tools](#maintaining-built-in-cli-tools). |
| Language toolchains in `/usr/bin` | C/C++, Rust Nightly, Go, Python, Node.js LTS, Nix, and format tooling |
| Offline VS Code extensions        | Preinstalled extensions and read-only `Machine/settings.json` |
| `devcontainer.metadata` label     | `init`, `overrideCommand`, `.devcontainer` read-only mount, `devcontainer-tasks` (`postCreate` / `postStart`)  |
| Declarative cache contract        | `data/cache-layout.json` and OCI label `devcontainers.nix.cache-layout`                                        |
| Native Wayland forwarding         | `devcontainer-gui-env` + `wayland-info`                                                                        |
| GitHub CLI (`gh`)                 | Omitted by design                                                                                              |

Use a project `rust-toolchain.toml` or Nix `devShell` to select Rust Stable or a pinned compiler release. [Rust version pinning](docs/packages-and-devshell.md#rust-nightly-default-and-pinning-project-versions)

## Quick Start

Minimal `.devcontainer/devcontainer.json` for standard `/workspaces/<repo>` projects with host UID/GID `1000:1000`:

```json
{
  "image": "ghcr.io/hellodword/devcontainers-dev:latest"
}
```

The image `devcontainer.metadata` label configures `remoteUser = "vscode"`, `init = true`, `overrideCommand = true`, read-only `.devcontainer` bind protection, offline VS Code extension projection (`postCreate`), and Wayland / local Nix cache refresh (`postStart`).

Use the image's single-user Nix defaults for local builds. The host controls nested namespaces, KVM access, signing agents and DNS. See [Choosing where to run development checks](docs/security-and-sharing.md#choosing-where-to-run-development-checks) for Chromium, VM tests, Git signing and applications that require real public IP addresses.

## Local Build, Load, Cache Contract, and Verification

Build the OCI Image Layout (`index.json` containing the `latest` manifest):

```bash
nix build .#oci
```

Load the built image directly into the local Docker daemon:

```bash
nix run .#load
```

Query the declarative cache layout contract via the repository file or OCI image metadata:

```bash
jq . data/cache-layout.json
docker image inspect --format '{{ index .Config.Labels "devcontainers.nix.cache-layout" }}' ghcr.io/hellodword/devcontainers-dev:latest | jq .
```

The `nix-ci verify` suite checks formatting, static contracts, toolchains, metadata, extensions, OCI layout, and digest-preserving publication. The `editor` check replays lifecycle transitions and Sway window focus changes with a controlled clock. The VM tests exercise the container runtime, `gVisor`, and an offline VS Code session with a native Wayland window.

```bash
nix run .#verify
# Run all non-VM checks, including editor synchronization, without KVM:
nix run .#verify -- --skip-vms
# Run only the editor synchronization tests:
nix build --no-link .#checks.x86_64-linux.editor
# Validate against a local unpushed core infra checkout without modifying flake.lock:
nix run .#verify -- --override-input core "git+file:///workspaces/nixos-config?dir=infra"
```

### Maintaining built-in CLI tools

Add or remove a package in its source list. A plain package installs the tool. A record with `checks` also runs the listed commands during the fast toolchain check. [Nixpkgs CLI packages](nix/foundation.nix), [CLI packages from the independent tool input](nix/agents.nix)

```nix
{
  package = pkgs.hello;
  checks = [ [ "hello" "--help" ] ];
}
```

Run `nix build --no-link .#checks.x86_64-linux.toolchains` to check the assembled tools.

## Image Tags and Digest Pinning

Published releases under `ghcr.io/hellodword/devcontainers-dev` expose two tags sharing the exact OCI manifest digest:

- `:latest` — floating tag tracking `master`;
- `:sha-<40-char-commit>` — immutable commit-pinned tag.

For reproducible builds and thin UID/GID derivations, pin by immutable commit tag or manifest digest:

```text
ghcr.io/hellodword/devcontainers-dev@sha256:<manifest-digest>
```

## Documentation

- [docs/usage.md](docs/usage.md) — Workspace layouts, `.devcontainer` read-only mounts, 6-line `Dockerfile` UID/GID derivation, and entrypoint account boundaries.
- [docs/packages-and-devshell.md](docs/packages-and-devshell.md) — Built-in toolchains, Rust Nightly & version pinning, `devpkg` package/library management, and offline `nix develop` store reuse.
- [docs/gui-and-cache.md](docs/gui-and-cache.md) — Native Wayland forwarding, three-tier Nix cache composition (image layers, explicit host `harmonia`, and signed `ncps` cache), client cache setup, and OCI layer layout.
- [docs/security-and-sharing.md](docs/security-and-sharing.md) — Container-to-host threat model, standalone `docker run` hardening, declarative `cache-layout.json` pools, and scheduled idle cache reclamation.
