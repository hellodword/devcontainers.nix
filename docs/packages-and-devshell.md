# Built-in Toolchains, `devpkg`, and Offline `devShell` Reuse

## Built-in Language and Format Toolchains

The language and format toolchains ship in dedicated `/nix/store` layers. Their executables are linked into `/usr/bin`, and `/nix/var/nix/gcroots/docker/` anchors their store paths for offline use. The image also provides offline editor extensions and configures shared caches. [Toolchain declarations](../nix/toolchains), [VS Code configuration](../nix/editor.nix), [Cache layout](../data/cache-layout.json)

## Rust Nightly Default and Pinning Project Versions

The image ships the **Rust Nightly** toolchain by default (including `rust-src`, `rustfmt`, `clippy`, and `rust-analyzer`) rather than Rust Stable. `/usr/bin/rustc` and `/usr/bin/cargo` invoke this pre-installed Nightly toolchain directly offline, while `/usr/bin/rustup` is available on `PATH` for project-level toolchain management.

Projects that require **Rust Stable** or a **specific compiler version** use one of two standard approaches:

1. **Declarative `flake.nix` `devShell` (recommended for Nix projects and offline reproducibility)**:
   Pin the desired channel or version with `oxalica/rust-overlay` in the project's `flake.nix`:

   ```nix
   devShells.x86_64-linux.default = pkgs.mkShell {
     packages = [
       pkgs.rust-bin.stable."1.85.0".default
     ];
   };
   ```

   Enter the shell with `nix develop`.

2. **`rust-toolchain.toml` with `rustup` (for standard Cargo repositories)**:
   Commit a `rust-toolchain.toml` at the repository root:
   ```toml
   [toolchain]
   channel = "stable"
   components = ["rustfmt", "clippy", "rust-analyzer"]
   ```
   Install and activate the pinned toolchain inside user-owned `RUSTUP_HOME` (`/home/vscode/.local/share/rustup`) via `rustup toolchain install`, or prepend `/home/vscode/.local/share/cargo/bin` after running `rustup default stable`.

## Ad-Hoc Packages and Libraries with `devpkg`

The image bundles the locked `nixpkgs` source tree at `/usr/share/devcontainer/nixpkgs`. Use `devpkg` to manage user-scoped CLI packages, runtime shared libraries (`NIX_LD_LIBRARY_PATH`), and C/C++ build headers (`CPATH`, `LIBRARY_PATH`, `PKG_CONFIG_PATH`, `CMAKE_PREFIX_PATH`) without root privileges:

```bash
# Install, list, and remove CLI tools in the user Nix profile
devpkg add patchelf
devpkg list --json
devpkg remove patchelf

# Expose shared libraries to dynamically linked binaries via nix-ld
devpkg add-lib zlib
devpkg list-lib

# Expose headers, static/shared libraries, and pkg-config files to compilers
devpkg add-dev-lib zlib openssl
devpkg list-dev-lib
devpkg remove-dev-lib openssl
```

Packages whose store closures already exist in the image install instantaneously even with `--network none`.

## Offline `devShell` Store Reuse

Running `nix-store --gc` inside a container collects unreferenced temporary builds while preserving every pre-baked toolchain path, `stdenv`, `/usr/share/devcontainer/nixpkgs`, and `/usr/share/devcontainer/rust-overlay` via `/nix/var/nix/gcroots/docker/`.

When a project locks the matching `nixpkgs` tree (or references `path:/usr/share/devcontainer/nixpkgs`), `nix develop --offline` evaluates and enters the shell with zero network downloads:

```bash
nix develop --offline --command cargo build --offline
```
