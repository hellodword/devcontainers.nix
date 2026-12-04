# Ordered fine-grained /nix/store OCI layers for the devcontainer image.
{
  pkgs,
  lib,
  inputs,
  nix2container,
  foundation,
  cToolchain,
  goToolchain,
  pythonToolchain,
  nodejsToolchain,
  nixLangToolchain,
  formatsToolchain,
  rustModule,
  agents,
  editor,
  runtime,
}:
let
  expandUsrOutputs =
    pkgsList:
    lib.concatMap (
      drv:
      if (!(drv.outputSpecified or false)) && (drv.meta.outputsToInstall or null) != null then
        map (outName: drv.${outName}) drv.meta.outputsToInstall
      else
        [ drv ]
    ) pkgsList;

  mkDomainSplit =
    {
      name,
      deps,
      priorDeps,
      smallBuckets ? 1,
      singleLayer ? false,
      pinnedLeaves ? [ ],
    }:
    pkgs.runCommandLocal "devcontainer-layer-split-${name}"
      {
        __structuredAttrs = true;
        exportReferencesGraph = {
          domain = deps;
          prior = priorDeps;
        };
        nativeBuildInputs = [ pkgs.python3 ];
      }
      ''
        mkdir -p "$out"
        python3 -IB ${./split_layers.py} \
          --attrs .attrs.json \
          --out-dir "$out" \
          --small-buckets ${toString smallBuckets} \
          ${lib.optionalString singleLayer "--single-layer"} \
          ${lib.concatMapStringsSep " " (leaf: "--pinned-leaf ${lib.escapeShellArg leaf}") pinnedLeaves}
      '';

  mkDomainLayer =
    {
      name,
      deps,
      priorDeps ? [ ],
      priorLayers ? [ ],
      smallBuckets ? 1,
      singleLayer ? false,
      pinnedLeaves ? [ ],
    }:
    let
      splitDir = mkDomainSplit {
        inherit
          name
          deps
          priorDeps
          smallBuckets
          singleLayer
          pinnedLeaves
          ;
      };
    in
    (nix2container.buildLayer {
      inherit deps;
      layers = priorLayers;
      layersFile = "${splitDir}/split.json";
      permsFile = "${splitDir}/perms.json";
      metadata.created_by = "devcontainers.nix store domain ${name}";
    })
    // {
      # Flatten prior layers explicitly so buildImage never expands transitive duplicates.
      nestedLayers = [ ];
    };

  domainSpecs = [
    {
      name = "system-libs-and-fonts";
      deps =
        foundation.runtimeLayerPackages
        ++ expandUsrOutputs foundation.runtimeUsrPackages
        ++ foundation.extraStoreObjects;
      smallBuckets = 4;
    }
    {
      name = "foundation-cli";
      deps = expandUsrOutputs foundation.cliUsrPackages;
      smallBuckets = 4;
    }
    {
      name = "toolchain-c";
      deps = expandUsrOutputs cToolchain.usrPackages ++ cToolchain.storeOnly;
      smallBuckets = 3;
    }
    {
      name = "toolchain-go";
      deps = expandUsrOutputs goToolchain.usrPackages;
      smallBuckets = 2;
    }
    {
      name = "toolchain-python";
      deps = expandUsrOutputs pythonToolchain.usrPackages;
      smallBuckets = 3;
    }
    {
      name = "toolchain-nodejs";
      deps = expandUsrOutputs nodejsToolchain.usrPackages ++ [ pkgs.corepack ];
      smallBuckets = 3;
    }
    {
      name = "toolchain-nix-and-formats";
      deps = expandUsrOutputs (nixLangToolchain.usrPackages ++ formatsToolchain.usrPackages);
      smallBuckets = 3;
    }
    {
      name = "nixpkgs-source";
      deps = [ inputs.nixpkgs.outPath ];
      singleLayer = true;
    }
    {
      name = "nix-index-database";
      deps = expandUsrOutputs foundation.nixIndexUsrPackages;
      singleLayer = true;
    }
    {
      name = "vscode-extensions-oss";
      deps = editor.ossPackages;
      smallBuckets = 4;
    }
    {
      name = "agents-oss";
      deps = expandUsrOutputs agents.ossPackages;
      smallBuckets = 2;
      pinnedLeaves = [
        "${agents.opencode}"
        "${agents.codex}"
        "${agents.paseo}"
        "${agents.pi}"
      ];
    }
    {
      name = "toolchain-rust";
      deps = expandUsrOutputs rustModule.usrPackages ++ [
        pkgs.rustup
        inputs.rust-overlay.outPath
      ];
      smallBuckets = 2;
    }
    {
      name = "devcontainer-runtime";
      deps = expandUsrOutputs runtime.helpers;
      singleLayer = true;
    }
    {
      name = "vscode-extensions-restricted";
      deps = editor.restrictedPackages;
      singleLayer = true;
    }
    {
      name = "agents-restricted";
      deps = expandUsrOutputs agents.restrictedPackages;
      singleLayer = true;
    }
  ];

  foldedDomains =
    lib.foldl'
      (
        acc: spec:
        let
          layer = mkDomainLayer (
            spec
            // {
              priorDeps = acc.deps;
              priorLayers = acc.layers;
            }
          );
        in
        {
          deps = acc.deps ++ spec.deps;
          layers = acc.layers ++ [ layer ];
        }
      )
      {
        deps = [ ];
        layers = [ ];
      }
      domainSpecs;

  imageLayers = foldedDomains.layers;
in
{
  inherit
    mkDomainLayer
    imageLayers
    ;
}
