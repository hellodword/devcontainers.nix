# Signed OCI cache configuration and redistribution policy for devcontainers.nix.
{
  core,
  lib,
}:
let
  identity = builtins.fromJSON (builtins.readFile ./cache-identity.json);
  privateIdentity = identity // {
    repository = "${identity.repository}-private";
  };

  supportsPrivateTarget = (builtins.functionArgs core.lib.cache.mkCacheConfig) ? privateTarget;

  config = core.lib.cache.mkCacheConfig (
    {
      target = identity;
      extraRepositories = [ core.lib.cache.coreIdentity ];
      listenAddress = "172.17.0.1";
      ciListenAddress = "127.0.0.2";
      port = 37515;
    }
    // lib.optionalAttrs supportsPrivateTarget {
      privateTarget = privateIdentity;
    }
  );

  mkPolicy = args: core.lib.cache.mkPolicy ({ inherit lib; } // args);
in
{
  inherit
    config
    mkPolicy
    ;
  inherit (config) public;
}
