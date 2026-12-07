{
  description = "Modular Nix/OCI development container image";

  inputs = {
    core.url = "github:hellodword/nixos-config/master?dir=infra";
    nixpkgs.follows = "core/nixpkgs";

    rust-overlay = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nix-vscode-extensions = {
      url = "github:nix-community/nix-vscode-extensions";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nix-index-database = {
      url = "github:nix-community/nix-index-database";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    treefmt-nix.follows = "core/treefmt-nix";
    llm-agents.url = "github:numtide/llm-agents.nix";
    nix2container = {
      url = "github:nlewo/nix2container";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    inputs@{
      self,
      core,
      nixpkgs,
      rust-overlay,
      nix-vscode-extensions,
      nix-index-database,
      treefmt-nix,
      nix2container,
      ...
    }:
    let
      system = "x86_64-linux";
      nixpkgsConfig = {
        allowUnfree = true;
        android_sdk.accept_license = true;
        oraclejdk.accept_license = true;
      };
      pkgs = import nixpkgs {
        inherit system;
        config = nixpkgsConfig;
        overlays = [
          nix-vscode-extensions.overlays.default
          (final: prev: {
            inherit (nix2container.packages.${system})
              nix2container
              nix2container-bin
              skopeo-nix2container
              ;
          })
          rust-overlay.overlays.default
          nix-index-database.overlays.nix-index
        ];
      };
      inherit (nixpkgs) lib;
      cacheLayout = builtins.fromJSON (builtins.readFile ./data/cache-layout.json);
      cache = import ./nix/cache.nix { inherit core lib; };
      ci = import ./nix/ci.nix {
        inherit self inputs system;
      };
      images = import ./nix/images.nix {
        inherit
          self
          pkgs
          lib
          inputs
          system
          cache
          cacheLayout
          ;
      };
      treefmtEval = treefmt-nix.lib.evalModule pkgs ./treefmt.nix;

      mkClosedShellApp =
        {
          name,
          runtimeInputs,
          text,
        }:
        let
          closedPath = lib.makeBinPath runtimeInputs;
        in
        pkgs.runCommand name
          {
            nativeBuildInputs = [ pkgs.shellcheck ];
          }
          ''
            mkdir -p "$out/bin"
            cat > "$out/bin/${name}" <<'WRAPPER_EOF'
            #!${pkgs.bash}/bin/bash
            set -euo pipefail
            export PATH=${lib.escapeShellArg closedPath}
            export PYTHONNOUSERSITE=1
            ${text}
            WRAPPER_EOF
            chmod 0755 "$out/bin/${name}"
            ${pkgs.bash}/bin/bash -n "$out/bin/${name}"
            shellcheck --shell=bash "$out/bin/${name}"
          '';

      loadAppPkg = mkClosedShellApp {
        name = "load-devcontainer-image";
        runtimeInputs = [
          pkgs.coreutils
          pkgs.docker-client
          pkgs.skopeo-nix2container
        ];
        text = ''
          export OCI_DIR=${lib.escapeShellArg "${images.oci}"}
          exec ${pkgs.bash}/bin/bash ${./scripts/load-image.sh} "$@"
        '';
      };

      publishAppPkg = mkClosedShellApp {
        name = "publish-devcontainers";
        runtimeInputs = [
          pkgs.coreutils
          pkgs.git
          pkgs.skopeo-nix2container
        ];
        text = ''
          exec ${pkgs.python3}/bin/python3 -I ${./scripts/publish.py} "$@"
        '';
      };

      nixCacheAppPkg =
        let
          cacheConfigJson = pkgs.writeText "devcontainers-nix-cache-config.json" (
            builtins.toJSON ci.cacheConfig
          );
          cacheConfigFile = pkgs.writeText "devcontainers-nix-cache-config.nix" ''
            builtins.fromJSON (builtins.readFile ${cacheConfigJson})
          '';
        in
        mkClosedShellApp {
          name = "devcontainers-nix-cache";
          runtimeInputs = [
            pkgs.bash
            pkgs.coreutils
            pkgs.git
            pkgs.gnugrep
            pkgs.nix
          ];
          text = ''
            use_baked_config=true
            for arg in "$@"; do
              case "$arg" in
                --project-dir | --project-dir=* | --config-file | --config-file=*)
                  use_baked_config=false
                  break
                  ;;
              esac
            done
            if [[ "$use_baked_config" == true ]]; then
              exec ${pkgs.bash}/bin/bash ${core.lib.cache.nixCacheScript} \
                --config-file ${cacheConfigFile} \
                --fragment-name "devcontainers-nix-cache.conf" \
                "$@"
            fi
            exec ${pkgs.bash}/bin/bash ${core.lib.cache.nixCacheScript} \
              --fragment-name "devcontainers-nix-cache.conf" \
              "$@"
          '';
        };

      verifyAppPkg = mkClosedShellApp {
        name = "verify-devcontainers";
        runtimeInputs = [
          core.packages.${system}.ci-tools
          pkgs.coreutils
          pkgs.git
          pkgs.jq
          pkgs.nix
        ];
        text = ''
          for arg in "$@"; do
            case "$arg" in
              -h | --help)
                exec ${core.packages.${system}.ci-tools}/bin/nix-ci verify "$@"
                ;;
            esac
          done

          project_dir=""
          has_project_dir=false
          state_dir=""
          has_state_dir=false
          idx=0
          args=("$@")
          while ((idx < ''${#args[@]})); do
            case "''${args[idx]}" in
              --project-dir)
                has_project_dir=true
                if ((idx + 1 >= ''${#args[@]})); then
                  exec ${core.packages.${system}.ci-tools}/bin/nix-ci verify "$@"
                fi
                project_dir="''${args[idx + 1]}"
                idx=$((idx + 2))
                ;;
              --project-dir=*)
                has_project_dir=true
                project_dir="''${args[idx]#--project-dir=}"
                idx=$((idx + 1))
                ;;
              --state)
                has_state_dir=true
                if ((idx + 1 >= ''${#args[@]})); then
                  exec ${core.packages.${system}.ci-tools}/bin/nix-ci verify "$@"
                fi
                state_dir="''${args[idx + 1]}"
                idx=$((idx + 2))
                ;;
              --state=*)
                has_state_dir=true
                state_dir="''${args[idx]#--state=}"
                idx=$((idx + 1))
                ;;
              *)
                idx=$((idx + 1))
                ;;
            esac
          done

          if [[ "$has_project_dir" == false ]]; then
            if ! project_dir="$(git rev-parse --show-toplevel 2>/dev/null)" || [[ -z "$project_dir" ]]; then
              echo "error: must run inside a devcontainers.nix Git checkout or pass --project-dir <git-checkout>" >&2
              exit 2
            fi
          fi

          project_dir="$(realpath -m -- "$project_dir")"
          if [[ ! -f "$project_dir/flake.nix" || ! -f "$project_dir/data/cache-layout.json" ]]; then
            echo "error: $project_dir is not a devcontainers.nix repository root" >&2
            exit 2
          fi
          if [[ ! -e "$project_dir/.git" ]]; then
            echo "error: $project_dir lacks .git metadata; pass --project-dir <git-checkout>" >&2
            exit 2
          fi

          temp_state=""
          cleanup() {
            if [[ -n "$temp_state" ]]; then
              rm -rf -- "$temp_state"
            fi
          }
          trap cleanup EXIT

          if [[ "$has_state_dir" == false ]]; then
            temp_state="$(mktemp -d "''${TMPDIR:-/tmp}/devcontainers-verify-XXXXXX")"
            state_dir="$temp_state"
          fi

          verify_cmd=(${core.packages.${system}.ci-tools}/bin/nix-ci verify)
          if [[ "$has_state_dir" == false ]]; then
            verify_cmd+=(--state "$state_dir")
          fi
          if [[ "$has_project_dir" == false ]]; then
            verify_cmd+=(--project-dir "$project_dir")
          fi
          verify_cmd+=("$@")
          "''${verify_cmd[@]}"

          if [[ -z "$(git -C "$project_dir" status --porcelain)" && -f "$state_dir/jobs/oci/index.json" ]]; then
            head_sha="$(git -C "$project_dir" rev-parse HEAD)"
            oci_dir="$state_dir/jobs/oci"
            manifest_hex="$(jq -er '.manifests[] | select(.annotations["org.opencontainers.image.ref.name"] == "latest") | .digest | sub("^sha256:"; "")' "$oci_dir/index.json")"
            config_hex="$(jq -er '.config.digest | sub("^sha256:"; "")' "$oci_dir/blobs/sha256/$manifest_hex")"
            image_rev="$(jq -er '.config.Labels["org.opencontainers.image.revision"]' "$oci_dir/blobs/sha256/$config_hex")"
            image_dirty="$(jq -er '.config.Labels["devcontainers.nix.dirty"]' "$oci_dir/blobs/sha256/$config_hex")"
            if [[ "$image_rev" != "$head_sha" ]]; then
              echo "error: clean checkout OCI revision label '$image_rev' != HEAD '$head_sha'" >&2
              exit 1
            fi
            if [[ "$image_dirty" != "false" ]]; then
              echo "error: clean checkout OCI image marked dirty ('$image_dirty')" >&2
              exit 1
            fi
          fi
        '';
      };
    in
    {
      formatter.${system} = treefmtEval.config.build.wrapper;

      packages.${system} = {
        inherit (images) image oci;
        default = images.oci;
      };

      apps.${system} = rec {
        load = {
          type = "app";
          program = "${loadAppPkg}/bin/load-devcontainer-image";
          meta.description = "Load ghcr.io/hellodword/devcontainers-dev:latest into the local Docker daemon";
        };
        publish = {
          type = "app";
          program = "${publishAppPkg}/bin/publish-devcontainers";
          meta.description = "Publish digest-preserving OCI tags to a registry";
        };
        nix-cache = {
          type = "app";
          program = "${nixCacheAppPkg}/bin/devcontainers-nix-cache";
          meta.description = "Print or install signed OCI and public Nix binary cache settings";
        };
        verify = {
          type = "app";
          program = "${verifyAppPkg}/bin/verify-devcontainers";
          meta.description = "Run static checks, OCI layout validation, release tests, and VM acceptance suites";
        };
        default = load;
      };

      checks.${system} = {
        formatting = treefmtEval.config.build.check self;
        lint = import ./nix/lint.nix {
          inherit
            self
            pkgs
            lib
            images
            cacheLayout
            ;
        };
        toolchains =
          let
            toolchainsTestSrc = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [
                ./data/cache-layout.json
                ./tests/check_toolchains.py
              ];
            };
          in
          pkgs.runCommand "devcontainers-toolchains"
            {
              nativeBuildInputs = [ pkgs.python3 ];
            }
            ''
              export HOME="$TMPDIR/home"
              export XDG_CONFIG_HOME="$TMPDIR/config"
              export XDG_CACHE_HOME="$TMPDIR/cache"
              mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME"
              ${pkgs.python3}/bin/python3 -sE ${toolchainsTestSrc}/tests/check_toolchains.py \
                --usr-root ${images.usrRoot} \
                --filesystem-root ${images.filesystemRoot} \
                --oci-dir ${images.oci} \
                --cache-layout ${toolchainsTestSrc}/data/cache-layout.json \
                --server-roots-json ${lib.escapeShellArg (builtins.toJSON images.editor.serverRoots)} \
                --extension-store-paths-json ${lib.escapeShellArg (builtins.toJSON images.editor.extensionStorePaths)}
              touch "$out"
            '';
        runtime-cache =
          let
            tiniClosure = pkgs.closureInfo { rootPaths = [ pkgs.tini ]; };
            runtimeCacheTestSrc = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [
                ./data/cache-layout.json
                ./tests/check_runtime_cache.py
              ];
            };
          in
          pkgs.runCommand "devcontainers-runtime-cache"
            {
              nativeBuildInputs = [ pkgs.python3 ];
            }
            ''
              export HOME="$TMPDIR/home"
              export XDG_CACHE_HOME="$TMPDIR/cache"
              export NIX_STATE_DIR="$TMPDIR/nix/var/nix"
              export NIX_LOG_DIR="$TMPDIR/nix/var/log/nix"
              export NIX_CONF_DIR="$TMPDIR/nix/etc"
              unset NIX_REMOTE
              mkdir -p "$HOME" "$XDG_CACHE_HOME" "$NIX_STATE_DIR" "$NIX_LOG_DIR" "$NIX_CONF_DIR"
              printf 'sandbox = false\nexperimental-features = nix-command flakes\n' > "$NIX_CONF_DIR/nix.conf"
              ${pkgs.nix}/bin/nix-store --load-db < ${tiniClosure}/registration
              ${pkgs.python3}/bin/python3 -sE ${runtimeCacheTestSrc}/tests/check_runtime_cache.py \
                --runtime-lib ${images.runtime.runtimeLibrary} \
                --post-build-hook ${images.runtime.devcontainer-nix-post-build}/bin/devcontainer-nix-post-build \
                --nix-bin ${pkgs.nix}/bin/nix \
                --sample-store-path ${pkgs.tini}
              touch "$out"
            '';
        publish =
          let
            publishTestSrc = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [
                ./flake.lock
                ./scripts/publish.py
                ./tests/check_publish.py
                ./tests/test_publish.py
              ];
            };
          in
          pkgs.runCommand "devcontainers-publish"
            {
              nativeBuildInputs = [
                pkgs.distribution
                pkgs.git
                pkgs.python3
                pkgs.skopeo-nix2container
              ];
            }
            ''
              export HOME="$TMPDIR/home"
              export XDG_CONFIG_HOME="$TMPDIR/config"
              export XDG_CACHE_HOME="$TMPDIR/cache"
              export XDG_RUNTIME_DIR="$TMPDIR/run"
              mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_RUNTIME_DIR"
              (cd ${publishTestSrc} && ${pkgs.python3}/bin/python3 -sE -B -m unittest discover -s tests -v)
              ${pkgs.python3}/bin/python3 -sE ${publishTestSrc}/tests/check_publish.py \
                --publish-bin ${publishAppPkg}/bin/publish-devcontainers
              touch "$out"
            '';
        vm-containers = import ./tests/vm/containers.nix {
          inherit
            pkgs
            core
            inputs
            images
            ;
        };
        vm-editor = import ./tests/vm/editor.nix {
          inherit
            pkgs
            core
            images
            ;
        };
      };

      devShells.${system}.default = pkgs.mkShellNoCC {
        shellHook = ''
          export PYTHONNOUSERSITE=1
        '';
        packages = [
          pkgs.skopeo-nix2container
          core.packages.${system}.ci-tools
          core.packages.${system}.oranc
          pkgs.actionlint
          pkgs.distribution
          pkgs.gh
          pkgs.git
          pkgs.jq
          pkgs.nix.out
          pkgs.nixfmt
          pkgs.prettier
          pkgs.python3
          pkgs.ruff
          pkgs.shellcheck
          pkgs.shfmt
          pkgs.tini
          pkgs.zstd
        ];
      };

      lib = builtins.seq ci.schemaVersion {
        inherit ci;
        ${system} = {
          inherit
            cache
            images
            pkgs
            publishAppPkg
            ;
        };
      };
    };
}
