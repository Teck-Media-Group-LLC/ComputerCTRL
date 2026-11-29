#!/usr/bin/env bash
# Install the release packages into official minimal distro root filesystems
# with each distro's own package manager, inside bubblewrap (no Docker/Podman
# needed), then run ComputerCTRL there as an unprivileged user.
#
# Usage: distro-install-test.sh DIST_DIR IMAGES_DIR
#   IMAGES_DIR contains:
#     ubuntu.tar.gz      ubuntu-base-24.04.x-base-amd64.tar.gz (cdimage.ubuntu.com)
#     fedora.oci.tar.xz  Fedora-Container-Base-Generic-*.oci.tar.xz (dl.fedoraproject.org)
#     arch.tar.zst       archlinux-bootstrap-x86_64.tar.zst (geo.mirror.pkgbuild.com)
# Needs: bwrap, bsdtar, python3.
set -euo pipefail
dist=$(cd -- "$1" && pwd); images=$(cd -- "$2" && pwd)
version=0.6.1
work=$(mktemp -d -t computerctrl-distro.XXXXXXXX)
trap 'chmod -R u+rwX "$work" 2>/dev/null; rm -rf -- "$work"' EXIT
log() { printf '[distro] %s\n' "$*" >&2; }

unpack_ubuntu() { mkdir -p "$1"; bsdtar -xf "$images/ubuntu.tar.gz" -C "$1"; }
unpack_arch() { bsdtar -xf "$images/arch.tar.zst" -C "$work"; mv "$work/root.x86_64" "$1"; }
unpack_fedora() {
  # OCI layout: index.json -> manifest -> single rootfs layer.
  local oci="$work/fedora-oci"; mkdir -p "$oci" "$1"
  bsdtar -xf "$images/fedora.oci.tar.xz" -C "$oci"
  local layer
  layer=$(python3 - "$oci" <<'PY'
import json, sys, pathlib
oci = pathlib.Path(sys.argv[1])
blob = lambda d: oci / 'blobs' / d.split(':')[0] / d.split(':')[1]
index = json.loads((oci / 'index.json').read_text())
manifest = json.loads(blob(index['manifests'][0]['digest']).read_text())
if manifest.get('mediaType', '').endswith('index.v1+json') or 'manifests' in manifest:
    manifest = json.loads(blob(manifest['manifests'][0]['digest']).read_text())
assert len(manifest['layers']) == 1, 'expected one rootfs layer'
print(blob(manifest['layers'][0]['digest']))
PY
)
  bsdtar -xf "$layer" -C "$1"
  rm -rf "$oci"
}

sandbox() {  # sandbox ROOT UID -- command...
  local root=$1 uid=$2; shift 3
  bwrap --unshare-all --die-with-parent --new-session \
    --bind "$root" / --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run \
    --ro-bind "$dist" /pkg --uid "$uid" --gid "$uid" \
    --setenv HOME "$([[ $uid == 0 ]] && echo /root || echo /tmp)" \
    --setenv PATH /usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    --unsetenv DISPLAY --unsetenv WAYLAND_DISPLAY --unsetenv DBUS_SESSION_BUS_ADDRESS \
    "$@"
}

run_checks() {  # run_checks ROOT NAME
  local root=$1 name=$2
  sandbox "$root" 1000 -- /bin/sh -c '
    set -e
    computerctrl --help | head -1
    computerctrl-python -c "import gi; gi.require_version(\"Gtk\",\"3.0\"); from gi.repository import Gtk; print(\"python+gi ok\")" 2>/dev/null
    printf "%s\n" "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-06-18\",\"capabilities\":{},\"clientInfo\":{\"name\":\"distro-test\",\"version\":\"1\"}}}" \
      | timeout 20 computerctrl-mcp 2>/dev/null | head -c 200 | grep -q "\"name\":\"computerctrl-mcp\"" && echo "mcp initialize ok"
  '
  [[ -x "$root/opt/computerctrl/AppDir/AppRun" ]]
  [[ -s "$root/usr/share/doc/computerctrl/LICENSE" ]]
  log "$name: PASS"
}

results=()
test_distro() {  # test_distro NAME UNPACKER INSTALL_CMD
  local name=$1 unpack=$2 install=$3 root="$work/$1"
  log "$name: unpack base image"
  "$unpack" "$root"
  # The sandbox's root has no CAP_DAC_OVERRIDE, so make the extracted tree
  # writable the way real root would find it (Fedora ships 0555 system dirs).
  chmod -R u+rwX "$root"
  # pacman hands its download dir to the unmapped `alpm` user; not possible in
  # a single-uid sandbox, so disable that in the test copy only.
  if [[ -f "$root/etc/pacman.conf" ]]; then sed -i 's/^DownloadUser/#DownloadUser/' "$root/etc/pacman.conf"; fi
  log "$name: install with native package manager"
  if sandbox "$root" 0 -- /bin/sh -c "$install" && run_checks "$root" "$name"; then
    results+=("$name: PASS")
  else
    results+=("$name: FAIL")
  fi
  chmod -R u+rwX "$root" 2>/dev/null; rm -rf -- "$root"
}

test_distro ubuntu-24.04 unpack_ubuntu \
  "dpkg -i /pkg/computerctrl_${version}_amd64.deb && dpkg -s computerctrl | grep -q '^Status: install ok installed'"
test_distro fedora-44 unpack_fedora \
  "rpm -i --nosignature /pkg/computerctrl-${version}-1.x86_64.rpm && rpm -q computerctrl"
test_distro arch unpack_arch \
  "pacman -U --noconfirm --needed /pkg/computerctrl-${version}-1-x86_64.pkg.tar.zst >/dev/null && pacman -Q computerctrl"
printf '%s\n' "${results[@]}"
for result in "${results[@]}"; do [[ $result == *PASS ]] || exit 1; done
