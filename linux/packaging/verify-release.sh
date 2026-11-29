#!/usr/bin/env bash
set -euo pipefail
log() { printf '[verify] %s\n' "$*" >&2; }
packaging_dir=$(cd -- "$(dirname -- "$0")" && pwd)
dist=${1:-"$packaging_dir/../dist/0.6.1"}
dist=$(cd -- "$dist" && pwd)
work=$(mktemp -d -t computerctrl-verify.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
for command in python3 bsdtar tar sha256sum; do command -v "$command" >/dev/null; done
artifacts=(computerctrl-0.6.1-x86_64.AppImage computerctrl_0.6.1_amd64.deb \
  computerctrl-0.6.1-1.x86_64.rpm computerctrl-0.6.1-x86_64.tar.gz \
  computerctrl-0.6.1-1-x86_64.pkg.tar.zst)
for file in "${artifacts[@]}" licenses.json build-info.json flake.lock upstream-text-exceptions.json SHA256SUMS; do
  [[ -s "$dist/$file" ]] || { log "Missing artifact: $file"; exit 1; }
done
log 'Verify checksums and required checksum entries'
(cd "$dist" && sha256sum --check --strict SHA256SUMS)
for file in "${artifacts[@]}" licenses.json build-info.json flake.lock upstream-text-exceptions.json; do
  grep -Fqx "$(sha256sum "$dist/$file" | cut -d ' ' -f 1)  $file" "$dist/SHA256SUMS"
done
log 'Extract every format without installing or requesting desktop permission'
mkdir -p "$work/image" "$work/deb" "$work/rpm" "$work/tar" "$work/arch"
(cd "$work/image" && "$dist/${artifacts[0]}" --appimage-extract >/dev/null)
bsdtar -xf "$dist/${artifacts[1]}" -C "$work/deb"
data=$(find "$work/deb" -maxdepth 1 -name 'data.tar.*' -print -quit)
[[ -n $data ]]
mkdir "$work/deb/payload"
bsdtar -xf "$data" -C "$work/deb/payload"
bsdtar -xf "$dist/${artifacts[2]}" -C "$work/rpm"
tar -xzf "$dist/${artifacts[3]}" -C "$work/tar"
bsdtar -xf "$dist/${artifacts[4]}" -C "$work/arch"
[[ -s "$work/arch/.PKGINFO" && -s "$work/arch/.MTREE" ]]
grep -qx "pkgver = 0.6.1-1" "$work/arch/.PKGINFO"
roots=("$work/image/squashfs-root" "$work/deb/payload" "$work/rpm" \
  "$work/tar/computerctrl-0.6.1/payload" "$work/arch")
for root in "${roots[@]}"; do
  docs="$root/usr/share/doc/computerctrl"
  [[ -s "$docs/LICENSE" && -s "$docs/THIRD_PARTY_NOTICES.md" && -s "$docs/licenses.json" ]]
  for file in LICENSE THIRD_PARTY_NOTICES.md; do
    cmp "$docs/$file" "$packaging_dir/../../$file"
  done
  for file in licenses.json build-info.json flake.lock upstream-text-exceptions.json; do cmp "$docs/$file" "$dist/$file"; done
  python3 "$packaging_dir/audit-payload.py" "$root"
done
log 'Check all packaged commands, units, and actual closure inventory'
python3 - "$work" "$dist/licenses.json" <<'PY'
import hashlib, json, os, sys
from pathlib import Path
work = Path(sys.argv[1])
manifest = json.loads(Path(sys.argv[2]).read_text())
assert manifest['build']['inputs']['nixpkgs']['rev']
expected = {Path(entry['storePath']).name for entry in manifest['closure']}
appdirs = [work/'image/squashfs-root', work/'deb/payload/opt/computerctrl/AppDir',
           work/'rpm/opt/computerctrl/AppDir', work/'arch/opt/computerctrl/AppDir',
           work/'tar/computerctrl-0.6.1/payload/opt/computerctrl/AppDir']
commands = ['computerctrl', 'computerctrl-mcp', 'computerctrl-wayland',
            'computerctrl-tray', 'computerctrl-hud', 'computerctrl-worker', 'computerctrl-python']
for appdir in appdirs:
    actual = {p.name for p in (appdir/'nix/store').iterdir()}
    assert actual == expected, (appdir, actual ^ expected)
    target = (appdir/'entrypoint').readlink()
    assert str(target).startswith('/nix/store/')
    app = appdir / str(target).lstrip('/')
    assert app.is_file()
    for command in commands:
        assert (app.parent/command).is_file(), command
def resolve_in_bundle(appdir, link):
    # Map a symlink target into the bundle itself: absolute /nix/store targets
    # resolve under appdir (never the builder's host store); relative targets
    # resolve against the link's own directory.
    target = os.readlink(link)
    base = appdir / target.lstrip('/') if target.startswith('/') else link.parent / target
    return Path(os.path.normpath(base))
def fingerprint(appdir):
    # Logical content. Packagers may store directory symlinks as real copies
    # (deb/rpm), while the AppImage and tarball keep them as links. Both expose
    # identical files, so directory symlinks are expanded in-bundle and every
    # regular file and file symlink must still match exactly.
    result = {}
    def walk(physical, logical, depth=0):
        assert depth < 40, f'symlink loop under {physical}'
        for entry in sorted(os.listdir(physical)):
            path = physical/entry
            relative = f'{logical}/{entry}' if logical else entry
            if path.is_symlink():
                resolved = resolve_in_bundle(appdir, path)
                inside = str(resolved).startswith(str(appdir))
                if inside and resolved.is_dir():
                    result[relative] = ('directory',)
                    walk(resolved, relative, depth + 1)
                elif inside and resolved.is_file():
                    # packagers may also materialize file links inside copied trees;
                    # compare by the content the link resolves to.
                    with resolved.open('rb') as stream:
                        result[relative] = ('file', hashlib.file_digest(stream, 'sha256').hexdigest())
                else:
                    result[relative] = ('symlink', os.readlink(path))
            elif path.is_dir():
                result[relative] = ('directory',)
                walk(path, relative, depth)
            elif path.is_file():
                with path.open('rb') as stream:
                    result[relative] = ('file', hashlib.file_digest(stream, 'sha256').hexdigest())
    walk(appdir, '')
    return result
baseline = fingerprint(appdirs[0])
for appdir in appdirs[1:]:
    current = fingerprint(appdir)
    if current != baseline:
        diff = sorted(set(current.items()) ^ set(baseline.items()))[:10]
        raise AssertionError(f'AppDir content differs: {appdir}: {diff}')
for root in [work/'deb/payload', work/'rpm', work/'tar/computerctrl-0.6.1/payload', work/'arch']:
    for command in commands:
        wrapper = root/'usr/bin'/command
        assert wrapper.is_file() and wrapper.stat().st_mode & 0o111
        assert '/opt/computerctrl/AppDir/AppRun ' + command in wrapper.read_text()
    for name in ['computerctrl-wayland', 'computerctrl-tray']:
        unit = root/'usr/lib/systemd/user'/f'{name}.service'
        assert f'ExecStart=/usr/bin/{name}' in unit.read_text()
    assert (root/'usr/share/applications/org.teck.ComputerCtrl.desktop').is_file()
missing = [e for e in manifest['closure'] if e['metadataStatus'] != 'available']
# Components without Nix license metadata whose licenses were reviewed and are
# listed in THIRD_PARTY_NOTICES.md. Anything new still requires review.
reviewed = ('alsa-topology-conf-', 'alsa-ucm-conf-', 'dconf-', 'dns-root-data-',
            'eng.traineddata', 'gawk-', 'gnugrep-', 'gnused-', 'gobject-introspection-',
            'hostname-', 'hwdata-', 'icu4c-', 'jq-', 'kbd-', 'mailcap-', 'nodejs-slim-',
            'oniguruma-', 'perl5', 'procps-', 'shared-mime-info-', 'xdg-user-dirs-',
            'xgcc-', 'fonts.conf')
unreviewed = [e for e in missing
              if not Path(e['storePath']).name.split('-', 1)[1].startswith(reviewed)]
print(f'{len(missing) - len(unreviewed)} store objects without Nix license metadata are covered by reviewed THIRD_PARTY_NOTICES entries.', file=sys.stderr)
if unreviewed:
    names = ', '.join(Path(e['storePath']).name.split('-', 1)[1] for e in unreviewed)
    print(f'{len(unreviewed)} unreviewed store objects require license review before publication: {names}', file=sys.stderr)
PY
log 'Run help from every extracted bundle with an empty, isolated desktop environment'
mkdir -p "$work/state" "$work/runtime"
chmod 0700 "$work/runtime"
for appdir in "$work/image/squashfs-root" "$work/deb/payload/opt/computerctrl/AppDir" \
  "$work/rpm/opt/computerctrl/AppDir" "$work/tar/computerctrl-0.6.1/payload/opt/computerctrl/AppDir"; do
  env -u ARGV0 DISPLAY= WAYLAND_DISPLAY= DBUS_SESSION_BUS_ADDRESS= \
    XDG_STATE_HOME="$work/state" XDG_RUNTIME_DIR="$work/runtime" \
    "$appdir/AppRun" computerctrl --help > "$work/help.txt"
  grep -q 'usage:' "$work/help.txt"
done
# Also test the documented no-FUSE single-file path. No portal is contacted.
env -u ARGV0 DISPLAY= WAYLAND_DISPLAY= DBUS_SESSION_BUS_ADDRESS= \
  XDG_STATE_HOME="$work/state" XDG_RUNTIME_DIR="$work/runtime" \
  "$dist/${artifacts[0]}" --appimage-extract-and-run computerctrl --help > "$work/help.txt"
grep -q 'usage:' "$work/help.txt"
log 'All release structure, checksum, content, and help checks passed'
