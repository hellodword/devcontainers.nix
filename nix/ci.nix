# Declarative outputs.lib.ci contract for devcontainer verification, cache publication, and multi-lane input updates.
{
  self,
  inputs,
  system ? "x86_64-linux",
}:
let
  inherit (inputs.core.lib.ci) mkProject;
  inherit (self.lib.${system}) cache images pkgs;
  checks = self.checks.${system};
  devShell = self.devShells.${system}.default;
in
mkProject {
  flake = self;
  inherit inputs;
  cacheConfig = cache.config;

  scopes.default = {
    description = "Verify devcontainer OCI layout, static contracts, runtime caches, and VM workflows";
    inherit system;
    build = {
      inherit (checks)
        formatting
        lint
        toolchains
        runtime-cache
        publish
        ;
      oci = self.packages.${system}.oci;
      publish-cli = self.lib.${system}.publishAppPkg;
      dev-shell = devShell;
    };
    exportJobs = [
      "oci"
      "publish-cli"
    ];
    vmGroups = [
      {
        name = "vm-containers";
        checks = {
          inherit (checks) vm-containers;
        };
      }
      {
        name = "vm-editor";
        checks = {
          inherit (checks) vm-editor;
        };
      }
    ];
    cachePolicy = cache.mkPolicy {
      flakeOutPath = toString self.outPath;
      candidates =
        images.foundation.storeDeps
        ++ images.toolchainsUsrPackages
        ++ images.agents.allPackages
        ++ images.editor.allPackages
        ++ checks.vm-editor.nodes.machine.environment.systemPackages
        ++ (devShell.nativeBuildInputs or [ ])
        ++ (devShell.buildInputs or [ ]);
      extraRestricted =
        images.agents.restrictedPackages
        ++ images.editor.restrictedPackages
        ++ [
          pkgs.vscode
          pkgs.vscode.vscodeServer
          pkgs.vscode-extensions.ms-vscode-remote.remote-containers
        ];
      extraExcluded = [
        images.image
        images.oci
      ];
      bundles = [
        images.image.drvPath
        images.oci.drvPath
        checks.vm-editor.driver.drvPath
      ];
    };
  };

  update = {
    manualInputs = [ ];
    lanes = [
      {
        name = "tools";
        description = "Coding agents, VS Code extensions, Rust overlay, and nix-index database";
        inputs = [
          "llm-agents"
          "nix-vscode-extensions"
          "rust-overlay"
          "nix-index-database"
        ];
        commitTitle = "chore: update tool and agent flake inputs";
        branchPrefix = "automation/flake-update-tools";
      }
      {
        name = "base";
        description = "Shared core CI infrastructure and nix2container image builder";
        inputs = [
          "core"
          "nix2container"
        ];
        commitTitle = "chore: update core and container flake inputs";
        branchPrefix = "automation/flake-update-base";
      }
    ];
  };
}
