{
  description = "ComputerCTRL — desktop control and observation for AI agents";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.appimage.url = "github:ralismark/nix-appimage";
  inputs.appimage.inputs.nixpkgs.follows = "nixpkgs";
  outputs = { self, nixpkgs, appimage }:
    let
      linuxFlake = import ./linux/flake.nix;
    in
    linuxFlake.outputs { inherit self nixpkgs appimage; };
}
