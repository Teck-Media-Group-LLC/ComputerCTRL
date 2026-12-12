#!/usr/bin/env bash
set -euo pipefail
log() { printf '[release] %s\n' "$*" >&2; }
linux_dir=$(cd -- "$(dirname -- "$0")/.." && pwd)
repo_dir=$(cd -- "$linux_dir/.." && pwd)
version=$(tr -d '[:space:]' < "$linux_dir/VERSION")
dist="$linux_dir/dist/$version"
work=$(mktemp -d -t computerctrl-release.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
[[ $(uname -m) == x86_64 ]] || { log 'An x86-64 Linux builder is required'; exit 1; }
command -v nix >/dev/null
command -v nix-store >/dev/null
mkdir -p "$dist"
# Never overwrite artifacts from an earlier run or leave stale signed files.
if find "$dist" -mindepth 1 -print -quit | grep -q .; then
  log "Output directory is not empty: $dist (move it aside before rebuilding)"
  exit 1
fi
log 'Prepare a private, filtered local flake snapshot'
# path: is deliberate: new files need not be staged for a local release build.
# Resolve the root notice symlinks into this snapshot so no flake reads outside
# its source root. Only Linux runtime sources and packaging inputs are copied.
mkdir -p "$work/source"
cp "$linux_dir/"*.py "$linux_dir/computerctrl-mcp.mjs" \
  "$linux_dir/default.nix" "$linux_dir/flake.nix" "$linux_dir/README.md" \
  "$linux_dir/VERSION" "$work/source/"
cp -r "$linux_dir/desktop" "$linux_dir/systemd" "$linux_dir/packaging" "$work/source/"
cp "$repo_dir/LICENSE" "$repo_dir/THIRD_PARTY_NOTICES.md" "$work/source/"
if [[ -f "$linux_dir/flake.lock" ]]; then cp "$linux_dir/flake.lock" "$work/source/"; fi
flake="path:$work/source"
log 'Lock nixpkgs and nix-appimage; existing locks are retained'
nix flake lock "$flake"
cp "$work/source/flake.lock" "$linux_dir/flake.lock"
cp "$work/source/flake.lock" "$dist/flake.lock"
log 'Build release tools and app from the same locked nixpkgs'
# Persistent GC roots keep locally compiled components (codec-stripped ffmpeg,
# PipeWire, ImageMagick) across `nix-store --gc`, so rebuilds reuse them.
mkdir -p "$linux_dir/.gcroots"
nix build --builders '' "$flake#release-tools" --out-link "$linux_dir/.gcroots/release-tools"
export PATH="$linux_dir/.gcroots/release-tools/bin:$PATH"
nix build --builders '' "$flake#default" --out-link "$linux_dir/.gcroots/app"
app=$(readlink -f "$linux_dir/.gcroots/app")
log 'Record exact input revisions and actual runtime closure'
python3 - "$work/source/flake.lock" "$dist/build-info.json" "$version" <<'PY'
import json, sys
from pathlib import Path
lock = json.loads(Path(sys.argv[1]).read_text())
nodes = lock['nodes']
info = {'version': sys.argv[3], 'system': 'x86_64-linux',
        'inputs': {name: node['locked'] for name, node in nodes.items() if 'locked' in node}}
assert info['inputs']['nixpkgs']['rev']
assert info['inputs']['appimage']['rev']
Path(sys.argv[2]).write_text(json.dumps(info, indent=2, sort_keys=True) + '\n')
PY
nix-store -qR "$app" | sort > "$work/closure.txt"
python3 "$linux_dir/packaging/audit-payload.py" --record-upstream-exceptions \
  "$work/closure.txt" "$dist/upstream-text-exceptions.json"
nix eval --json "$flake#licenseMetadata" > "$work/metadata.json"
python3 "$linux_dir/packaging/generate-licenses.py" "$work/closure.txt" \
  "$work/metadata.json" "$dist/build-info.json" "$dist/licenses.json"
log 'Build the locked nix-appimage bundle and extract its full closure once'
# Reviewed upstream docs and implementation:
# https://github.com/ralismark/nix-appimage
# https://github.com/ralismark/nix-appimage/blob/main/appruns/userns-chroot/main.c
# mkAppImage wraps one executable and its full nix/store closure. The static
# type-2 runtime normally mounts squashfs with FUSE; --appimage-extract-and-run
# bypasses FUSE. AppRun still needs unprivileged Linux user/mount namespaces and
# /proc. It bind-mounts host root directories, replacing /nix with the bundle;
# it is NOT a security sandbox. No host glibc/Python/Node installation is needed.
# OpenGL host driver compatibility remains an upstream limitation. We use the
# locked library API rather than separately resolving nix bundle's bundler URL.
nix build --builders '' "$flake#appimage" --out-link "$linux_dir/.gcroots/appimage"
image=$(readlink -f "$linux_dir/.gcroots/appimage")
offset=$("$image" --appimage-offset)
[[ $offset =~ ^[0-9]+$ && $offset -gt 0 ]]
(cd "$work" && "$image" --appimage-extract >/dev/null)
appdir="$work/squashfs-root"
[[ -x "$appdir/AppRun" && -L "$appdir/entrypoint" ]]
chmod -R u+w "$appdir"
docs="$appdir/nix/store/${app##*/}/share/doc/computerctrl"
mkdir -p "$docs"
bundler_source=$(nix eval --raw "$flake#bundlerSource")
install -m 0644 "$bundler_source/LICENCE" "$docs/nix-appimage-LICENSE.txt"
cp "$dist/licenses.json" "$dist/build-info.json" "$dist/flake.lock" "$dist/upstream-text-exceptions.json" \
  "$repo_dir/SECURITY.md" "$repo_dir/CHANGELOG.md" "$docs/"
# Expose documents directly in AppDir too; absolute Nix symlinks are resolved
# by AppRun's namespace, but tools inspecting the extracted payload need files.
mkdir -p "$appdir/usr/share/doc/computerctrl"
cp -a "$docs/." "$appdir/usr/share/doc/computerctrl/"
log 'Repack this same AppDir into the final AppImage, preserving its runtime'
mksquashfs "$appdir" "$work/payload.squashfs" -noappend -all-root -no-progress
final_image="$dist/computerctrl-$version-x86_64.AppImage"
dd if="$image" of="$final_image" bs="$offset" count=1 status=none
cat "$work/payload.squashfs" >> "$final_image"
chmod 0755 "$final_image"
log 'Stage the identical extracted payload for deb, rpm and tar'
payload="$work/payload"
mkdir -p "$payload/opt/computerctrl" "$payload/usr/bin" \
  "$payload/usr/share/applications" "$payload/usr/share/doc/computerctrl" \
  "$payload/usr/lib/systemd/user"
cp -a "$appdir" "$payload/opt/computerctrl/AppDir"
for name in computerctrl computerctrl-mcp computerctrl-wayland computerctrl-tray computerctrl-hud computerctrl-worker computerctrl-python; do
  printf '#!/bin/sh\nexec /opt/computerctrl/AppDir/AppRun %s "$@"\n' "$name" > "$payload/usr/bin/$name"
  chmod 0755 "$payload/usr/bin/$name"
done
cp "$linux_dir/desktop/org.teck.ComputerCtrl.desktop" "$payload/usr/share/applications/"
# Upstream bundler icon collection is best effort. This tree has no product icon;
# do not ship screenshots or an unresolved Icon= reference.
sed -i '/^Icon=/d' "$payload/usr/share/applications/org.teck.ComputerCtrl.desktop"
cp "$linux_dir/systemd/"*.service "$payload/usr/lib/systemd/user/"
cp -a "$docs/." "$payload/usr/share/doc/computerctrl/"
# AppArmor userns profile: Ubuntu 23.10+ blocks unprivileged user namespaces
# unless a profile grants them, and AppRun needs one. The deb/rpm hooks install
# it only where AppArmor 4 is active; elsewhere they are no-ops.
mkdir -p "$payload/usr/share/computerctrl/apparmor"
install -m 0644 "$linux_dir/packaging/apparmor/computerctrl" "$payload/usr/share/computerctrl/apparmor/"
install -m 0755 "$linux_dir/packaging/apparmor/apparmor-install.sh" \
  "$linux_dir/packaging/apparmor/apparmor-remove.sh" "$payload/usr/share/computerctrl/apparmor/"
# Native dpkg-deb and rpmbuild package the payload as-is. (nfpm was dropped:
# it turns a symlink into an empty directory whenever the link target exists
# on the build host, which on a Nix builder is every bundled store link.)
deb_root="$work/deb-root"
cp -a "$payload" "$deb_root"
mkdir -p "$deb_root/DEBIAN"
installed_kib=$(du -sk --apparent-size "$payload" | cut -f1)
cat > "$deb_root/DEBIAN/control" <<EOF
Package: computerctrl
Version: $version
Architecture: amd64
Maintainer: Teck Media Group LLC <licensing@teckmedia.us>
Installed-Size: $installed_kib
Section: utils
Priority: optional
Homepage: https://teckmedia.us
Description: AI agent desktop observation and input runtime
 ComputerCTRL lets AI agents observe the screen and control the keyboard and
 mouse through a local MCP server. Self-contained bundle installed under
 /opt/computerctrl. Licensed under Apache-2.0; see LICENSE in
 /usr/share/doc/computerctrl.
EOF
printf '#!/bin/sh\nset -e\n/usr/share/computerctrl/apparmor/apparmor-install.sh\n' > "$deb_root/DEBIAN/postinst"
printf '#!/bin/sh\nset -e\nif [ "$1" = remove ]; then /usr/share/computerctrl/apparmor/apparmor-remove.sh; fi\n' > "$deb_root/DEBIAN/prerm"
chmod 0755 "$deb_root/DEBIAN/postinst" "$deb_root/DEBIAN/prerm"
dpkg-deb --root-owner-group -Zgzip --build "$deb_root" "$dist/computerctrl_${version}_amd64.deb"
rm -rf "$deb_root"
rpm_top="$work/rpmbuild"
mkdir -p "$rpm_top"/{BUILD,RPMS,SOURCES,SPECS,SRPMS,BUILDROOT}
rpmbuild -bb --quiet \
  --define "_topdir $rpm_top" \
  --define "_dbpath $rpm_top/rpmdb" \
  --define "payload $payload" \
  --define "release_version $version" \
  --define "_binary_payload w6.gzdio" \
  "$linux_dir/packaging/computerctrl.spec"
cp "$rpm_top/RPMS/x86_64/computerctrl-$version-1.x86_64.rpm" "$dist/"
rm -rf "$rpm_top"
tar_root="$work/computerctrl-$version"
mkdir -p "$tar_root"
cp -a "$payload" "$tar_root/payload"
cp "$linux_dir/packaging/install.sh" "$linux_dir/packaging/uninstall.sh" "$tar_root/"
chmod 0755 "$tar_root/"*.sh
tar -C "$work" -czf "$dist/computerctrl-$version-x86_64.tar.gz" "computerctrl-$version"
log 'Build the Arch Linux package (Arch, Omarchy, Manjaro, EndeavourOS)'
# Same layout makepkg produces: .MTREE, .PKGINFO and the files, owned by root,
# zstd-compressed. Built directly with bsdtar so no makepkg/fakeroot is needed.
arch_root="$work/arch-root"
cp -a "$payload" "$arch_root"
cat > "$arch_root/.PKGINFO" <<EOF
# Generated by build-release.sh
pkgname = computerctrl
pkgbase = computerctrl
pkgver = $version-1
pkgdesc = AI agent desktop observation and input runtime (self-contained bundle)
url = https://teckmedia.us
builddate = $(date +%s)
packager = Teck Media Group LLC <licensing@teckmedia.us>
size = $(du -sb --apparent-size "$payload" | cut -f1)
arch = x86_64
license = Apache-2.0
EOF
owner=(--uid 0 --gid 0 --uname root --gname root)
(cd "$arch_root" && LANG=C bsdtar "${owner[@]}" -cf - --format=mtree \
  --options='!all,use-set,type,uid,gid,mode,time,size,md5,sha256,link' \
  .PKGINFO opt usr | gzip -c -f -n > .MTREE)
(cd "$arch_root" && LANG=C bsdtar "${owner[@]}" -cf - .MTREE .PKGINFO opt usr) \
  | zstd -q -T0 -10 -o "$dist/computerctrl-$version-1-x86_64.pkg.tar.zst"
rm -rf "$arch_root"
log 'Hash every artifact, lockfile, and metadata file'
(cd "$dist" && sha256sum computerctrl-*.AppImage computerctrl_*.deb \
  computerctrl-*.rpm computerctrl-*.tar.gz computerctrl-*.pkg.tar.zst licenses.json build-info.json flake.lock upstream-text-exceptions.json > SHA256SUMS)
if [[ -n ${COMPUTERCTRL_SIGNING_KEY:-} ]]; then
  log 'Sign checksums and each artifact with minisign (private key path)'
  for artifact in "$dist/"*.AppImage "$dist/"*.deb "$dist/"*.rpm "$dist/"*.tar.gz "$dist/"*.pkg.tar.zst "$dist/SHA256SUMS"; do
    minisign -S -s "$COMPUTERCTRL_SIGNING_KEY" -m "$artifact"
  done
fi
log 'Verify packaged contents and launch the help command without a desktop'
"$linux_dir/packaging/verify-release.sh" "$dist"
log "Release artifacts prepared in $dist"
