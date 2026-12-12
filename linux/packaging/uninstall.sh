#!/usr/bin/env bash
set -euo pipefail
system=0
case "${1:-}" in
  '') [[ $# == 0 ]] ;;
  --system) [[ $# == 1 ]]; system=1 ;;
  *) echo 'Usage: uninstall.sh [--system]' >&2; exit 2 ;;
esac
if (( system )); then
  [[ $EUID == 0 ]] || { echo 'Use sudo for --system' >&2; exit 1; }
  destination=/opt/computerctrl; bin=/usr/bin; share=/usr/share; units=/usr/lib/systemd/user
else
  [[ $EUID != 0 ]] || { echo 'Use --system when running as root' >&2; exit 1; }
  destination="$HOME/.local/lib/computerctrl"; bin="$HOME/.local/bin"
  share="$HOME/.local/share"; units="$share/systemd/user"
fi
[[ ! -L "$destination" && -f "$destination/.computerctrl-install" ]] || { echo 'No tar installation found' >&2; exit 1; }
[[ $(cat "$destination/.computerctrl-install") == 'ComputerCTRL tar 0.6.1' ]] || { echo 'Unrecognized tar installation' >&2; exit 1; }
echo 'Stop and disable active ComputerCTRL user units before uninstalling.'
for name in computerctrl computerctrl-mcp computerctrl-wayland computerctrl-tray computerctrl-app computerctrl-glow computerctrl-hud computerctrl-worker computerctrl-python; do
  if printf '#!/bin/sh\nexec '\''%s/AppDir/AppRun'\'' %s "$@"\n' "$destination" "$name" | cmp -s - "$bin/$name"; then
    rm -- "$bin/$name"
  else
    echo "Preserving changed or missing command: $bin/$name"
  fi
done
rm -rf -- "$destination" "$share/doc/computerctrl"
rm -f -- "$share/applications/org.teck.ComputerCtrl.desktop" \
  "$units/computerctrl-tray.service" "$units/computerctrl-wayland.service"
echo 'Removed. Private user state and portal permissions were preserved.'
echo 'Run systemctl --user daemon-reload in your desktop session.'
