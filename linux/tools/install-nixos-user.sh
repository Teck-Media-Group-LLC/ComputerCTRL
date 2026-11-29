#!/usr/bin/env bash
set -euo pipefail
repo_dir=$(cd -- "$(dirname -- "$0")/.." && pwd)
runtime="$HOME/.local/share/computerctrl/runtime"
mkdir -p "$HOME/.local/share/computerctrl" "$HOME/.local/bin" \
  "$HOME/.local/share/applications" "$HOME/.config/systemd/user"
nix-build "$repo_dir/default.nix" --out-link "$runtime"
for name in computerctrl computerctrl-worker computerctrl-wayland computerctrl-tray computerctrl-hud computerctrl-python computerctrl-mcp; do
  destination="$HOME/.local/bin/$name"
  if [[ -e "$destination" && ! -L "$destination" ]]; then
    echo "Refusing to replace existing file: $destination" >&2
    exit 1
  fi
  ln -sfn "$runtime/bin/$name" "$destination"
done
install -m 0644 "$runtime/share/applications/org.teck.ComputerCtrl.desktop" "$HOME/.local/share/applications/"
install -m 0644 "$repo_dir/systemd/computerctrl-wayland.service" "$repo_dir/systemd/computerctrl-tray.service" \
  "$HOME/.config/systemd/user/"
sed -i 's|ExecStart=/usr/bin/|ExecStart=%h/.local/bin/|' \
  "$HOME/.config/systemd/user/computerctrl-wayland.service" \
  "$HOME/.config/systemd/user/computerctrl-tray.service"
systemctl --user daemon-reload
systemctl --user enable --now computerctrl-tray.service
echo 'Installed. Use the ComputerCtrl menu to start screen access.'
