# Static source linters, cache-layout contract checks, and compile-time cache redistribution assertions.
{
  self,
  pkgs,
  lib,
  images,
  cacheLayout,
}:
let
  ciManifest = import ./ci.nix { flake = self; };
  excludedSet = ciManifest.cache.excludedPaths;
  expectedExcluded =
    (map toString images.agents.restrictedPackages)
    ++ (map toString images.editor.restrictedPackages)
    ++ [
      (toString pkgs.vscode)
      (toString pkgs.vscode.vscodeServer)
    ];
  missingExcluded = builtins.filter (p: !(builtins.elem p excludedSet)) expectedExcluded;

  mounts = cacheLayout.mounts or [ ];
  mountIds = map (m: m.id) mounts;
  mountTargets = map (m: m.target) mounts;
  envMismatches = builtins.filter (
    m: m.env != null && (images.fullEnv.${m.env} or null) != m.target
  ) mounts;

  source = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../.github/workflows
      ../nix/split_layers.py
      ../runtime
      ../scripts
      ../tests
    ];
  };
in
assert lib.assertMsg (
  missingExcluded == [ ]
) "Restricted packages missing from cache.excludedPaths: ${builtins.toJSON missingExcluded}";
assert lib.assertMsg (mounts != [ ]) "data/cache-layout.json must declare a non-empty mounts list";
assert lib.assertMsg (
  builtins.length mountIds == builtins.length (lib.unique mountIds)
  && builtins.length mountTargets == builtins.length (lib.unique mountTargets)
) "data/cache-layout.json contains duplicate id or target entries";
assert lib.assertMsg (
  envMismatches == [ ]
) "data/cache-layout.json env mismatch against image Env: ${builtins.toJSON envMismatches}";
pkgs.runCommand "devcontainers-lint"
  {
    nativeBuildInputs = [
      pkgs.actionlint
      pkgs.ruff
      pkgs.shellcheck
    ];
  }
  ''
    cd ${source}
    actionlint .github/workflows/*.yml
    ruff check --no-cache nix/split_layers.py scripts/*.py tests/*.py runtime/*/*.py
    shellcheck --shell=bash scripts/*.sh runtime/devcontainer-gui-env/main.sh
    touch "$out"
  ''
