{
  description = "ComputerCTRL local Linux binary release build";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.appimage.url = "github:ralismark/nix-appimage";
  inputs.appimage.inputs.nixpkgs.follows = "nixpkgs";
  outputs = { self, nixpkgs, appimage }: let
    system = "x86_64-linux";
    version = nixpkgs.lib.strings.trim (builtins.readFile ./VERSION);
    pkgs = import nixpkgs { inherit system; };
    app = import ./default.nix { inherit pkgs; };
  in {
    devShells.${system}.wlroots-test = pkgs.mkShell {
      packages = [ pkgs.sway pkgs.grim pkgs.coreutils pkgs.findutils ];
      # The test receiver compiles incoming keymaps using libxkbcommon.
      LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [ pkgs.libxkbcommon ];
    };
    packages.${system} = {
    default = app;
    release-tools = pkgs.buildEnv {
      name = "computerctrl-release-tools";
      paths = [ pkgs.dpkg pkgs.rpm pkgs.zstd pkgs.squashfsTools pkgs.python3 pkgs.gnutar
        pkgs.gzip pkgs.coreutils pkgs.findutils pkgs.gnugrep pkgs.binutils
        pkgs.libarchive pkgs.minisign ];
    };
    # Use the bundler library so the final AppImage can be augmented with the
    # same license inventory shipped in the other formats before recompression.
    appimage = appimage.lib.${system}.mkAppImage {
      program = "${app}/bin/computerctrl-launcher";
      name = "computerctrl-${version}-x86_64.AppImage";
    };
    };
    licenseMetadata = import ./packaging/license-metadata.nix {
      inherit pkgs app;
      extraRoots = [
        appimage.packages.${system}.appimage-runtimes.appimage-type2-runtime
        appimage.packages.${system}.appimage-appruns.userns-chroot
      ];
    };
    bundlerSource = appimage.outPath;
  };
}
