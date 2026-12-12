#!/usr/bin/env bash
set -euo pipefail
enable_tray=1
case "${1:-}" in
  '') ;;
  --no-enable) enable_tray=0 ;;
  -h|--help)
    echo 'Usage: install-nixos-user.sh [--no-enable]' >&2
    exit 0 ;;
  *)
    echo "Unknown argument: $1" >&2
    echo 'Usage: install-nixos-user.sh [--no-enable]' >&2
    exit 2 ;;
esac
repo_dir=$(cd -- "$(dirname -- "$0")/.." && pwd)
runtime="$HOME/.local/share/computerctrl/runtime"
mkdir -p "$HOME/.local/share/computerctrl" "$HOME/.local/bin" \
  "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps" \
  "$HOME/.config/systemd/user"
if command -v nix >/dev/null 2>&1; then
  nix --extra-experimental-features 'nix-command flakes' build "path:$repo_dir" --out-link "$runtime"
else
  nix-build "$repo_dir/default.nix" --out-link "$runtime"
fi
for name in computerctrl computerctrl-worker computerctrl-wayland computerctrl-tray computerctrl-app computerctrl-glow computerctrl-hud computerctrl-python computerctrl-mcp; do
  destination="$HOME/.local/bin/$name"
  if [[ -e "$destination" && ! -L "$destination" ]]; then
    echo "Refusing to replace existing file: $destination" >&2
    exit 1
  fi
  ln -sfn "$runtime/bin/$name" "$destination"
done
install -m 0644 "$runtime/share/icons/hicolor/scalable/apps/computerctrl.svg" \
  "$runtime/share/icons/hicolor/scalable/apps/computerctrl-symbolic.svg" \
  "$HOME/.local/share/icons/hicolor/scalable/apps/"
install -m 0644 "$runtime/share/applications/org.teck.ComputerCtrl.desktop" "$HOME/.local/share/applications/"
sed -i \
  -e "s|^Exec=.*|Exec=$HOME/.local/bin/computerctrl-app|" \
  -e "s|^Icon=.*|Icon=$HOME/.local/share/icons/hicolor/scalable/apps/computerctrl.svg|" \
  "$HOME/.local/share/applications/org.teck.ComputerCtrl.desktop"
if [[ -f "$HOME/.local/share/icons/hicolor/index.theme" ]] && command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
else
  rm -f "$HOME/.local/share/icons/hicolor/icon-theme.cache"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
fi
install -m 0644 "$repo_dir/systemd/computerctrl-wayland.service" "$repo_dir/systemd/computerctrl-tray.service" \
  "$HOME/.config/systemd/user/"
sed -i 's|ExecStart=/usr/bin/|ExecStart=%h/.local/bin/|' \
  "$HOME/.config/systemd/user/computerctrl-wayland.service" \
  "$HOME/.config/systemd/user/computerctrl-tray.service"
systemctl --user daemon-reload
if (( enable_tray )); then
  systemctl --user enable --now computerctrl-tray.service
  echo 'Installed and started computerctrl-tray.service. Open ComputerCtrl (computerctrl-app) or use the tray menu to manage settings and start screen access.'
else
  echo 'Installed without enabling user services. Run computerctrl-app or systemctl --user start computerctrl-tray.service when ready.'
fi
