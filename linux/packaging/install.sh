#!/usr/bin/env bash
set -euo pipefail
archive=$(cd -- "$(dirname -- "$0")" && pwd)
system=0
case "${1:-}" in
  '') [[ $# == 0 ]] ;;
  --system) [[ $# == 1 ]]; system=1 ;;
  *) echo 'Usage: install.sh [--system]' >&2; exit 2 ;;
esac
if (( system )); then
  [[ $EUID == 0 ]] || { echo 'Use sudo for --system' >&2; exit 1; }
  destination=/opt/computerctrl
  bin=/usr/bin
  share=/usr/share
  units=/usr/lib/systemd/user
else
  [[ $EUID != 0 ]] || { echo 'Use --system when running as root' >&2; exit 1; }
  destination="$HOME/.local/lib/computerctrl"
  bin="$HOME/.local/bin"
  share="$HOME/.local/share"
  units="$share/systemd/user"
fi
# Quoted launcher paths support spaces. Reject characters needing shell/unit
# escaping instead of writing an ambiguous executable path.
case "$destination" in *"'"*|*'"'*|*$'\n'*|*$'\r'*|*'%'*|*'\'*) echo 'Unsupported install path' >&2; exit 1 ;; esac
commands=(computerctrl computerctrl-mcp computerctrl-wayland computerctrl-tray computerctrl-app computerctrl-glow computerctrl-hud computerctrl-worker computerctrl-python)
[[ ! -e "$destination" && ! -L "$destination" ]] || { echo "Already exists: $destination" >&2; exit 1; }
for name in "${commands[@]}"; do
  [[ ! -e "$bin/$name" && ! -L "$bin/$name" ]] || { echo "Already exists: $bin/$name" >&2; exit 1; }
done
for path in "$share/applications/org.teck.ComputerCtrl.desktop" "$share/doc/computerctrl" \
  "$units/computerctrl-tray.service" "$units/computerctrl-wayland.service"; do
  [[ ! -e "$path" && ! -L "$path" ]] || { echo "Already exists: $path" >&2; exit 1; }
done
echo "Installing ComputerCTRL to $destination"
mkdir -p "${destination%/*}" "$bin" "$share/applications" "$share/doc" "$units"
cp -a "$archive/payload/opt/computerctrl" "$destination"
printf 'ComputerCTRL tar 0.6.1\n' > "$destination/.computerctrl-install"
for name in "${commands[@]}"; do
  printf '#!/bin/sh\nexec '\''%s/AppDir/AppRun'\'' %s "$@"\n' "$destination" "$name" > "$bin/$name"
  chmod 0755 "$bin/$name"
done
cp -a "$archive/payload/usr/share/doc/computerctrl" "$share/doc/"
# The desktop file uses a quoted absolute path for launches outside shell PATH.
while IFS= read -r line; do
  case "$line" in
    Exec=*) printf 'Exec="%s/computerctrl-app"\n' "$bin" ;;
    *) printf '%s\n' "$line" ;;
  esac
done < "$archive/payload/usr/share/applications/org.teck.ComputerCtrl.desktop" > "$share/applications/org.teck.ComputerCtrl.desktop"
for unit in "$archive/payload/usr/lib/systemd/user/"*.service; do
  while IFS= read -r line; do
    case "$line" in
      ExecStart=/usr/bin/*)
        command=${line#ExecStart=/usr/bin/}
        name=${command%% *}
        args=${command#"$name"}
        printf 'ExecStart="%s/%s"%s\n' "$bin" "$name" "$args" ;;
      *) printf '%s\n' "$line" ;;
    esac
  done < "$unit" > "$units/${unit##*/}"
done
echo 'Installed. Units were not enabled or started.'
echo 'Run systemctl --user daemon-reload in your desktop session.'
