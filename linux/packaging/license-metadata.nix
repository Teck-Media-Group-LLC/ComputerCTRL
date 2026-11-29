{ pkgs, app, extraRoots ? [] }:
let
  lib = pkgs.lib;
  # Runtime references can originate in propagated packages, wrapper paths, or
  # generated environments. Walk derivation inputs and index ALL their outputs;
  # the Python manifest generator selects only nix-store -qR's actual closure.
  dependencyFields = [ "buildInputs" "nativeBuildInputs" "propagatedBuildInputs"
    "propagatedNativeBuildInputs" "depsBuildBuild" "depsBuildTarget"
    "depsHostHost" "depsTargetTarget" "runtimeDependencies" "paths" "extraLibs"
    "tessdata" "tesseractBase" ];
  roots = [ app ] ++ app.releaseDependencies ++ extraRoots;
  graph = builtins.genericClosure {
    startSet = map (drv: { key = drv.drvPath; inherit drv; }) roots;
    operator = item:
      let
        candidates = lib.concatMap (field:
          let value = item.drv.${field} or []; in
          if builtins.isList value then value
          else if lib.isDerivation value then [ value ] else []) dependencyFields;
        deps = builtins.filter lib.isDerivation candidates;
      in map (drv: { key = drv.drvPath; inherit drv; }) deps;
  };
  serialize = license: if builtins.isAttrs license then {
    name = license.fullName or (license.shortName or "unknown");
    spdxId = license.spdxId or null;
    url = license.url or null;
    free = license.free or null;
  } else { name = toString license; spdxId = null; url = null; free = null; };
in lib.concatMap (item:
  let
    drv = item.drv;
    licenses = drv.meta.license or [];
    normalized = if builtins.isList licenses then licenses else [ licenses ];
  in map (output: {
    storePath = toString drv.${output};
    name = drv.pname or drv.name;
    version = drv.version or null;
    licenses = map serialize normalized;
  }) (drv.outputs or [ "out" ])
) graph
