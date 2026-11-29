#!/usr/bin/env bash
# Run the extracted ComputerCTRL bundle in a bubblewrap sandbox that exposes
# none of the host's /nix, /usr, /etc or home: only the bundle, /proc, /dev
# and an empty /tmp. Proves the release does not depend on the NixOS host.
set -euo pipefail
appimage=$1
work=$(mktemp -d)
trap 'chmod -R u+w "$work" 2>/dev/null; rm -rf -- "$work"' EXIT
(cd "$work" && "$appimage" --appimage-extract >/dev/null)
bundle="$work/squashfs-root"
sandbox() {
  bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind "$bundle" /app --proc /proc --dev /dev --tmpfs /tmp \
    --dir /run/user/1000 --setenv HOME /tmp --setenv XDG_RUNTIME_DIR /run/user/1000 \
    --unsetenv DISPLAY --unsetenv WAYLAND_DISPLAY --unsetenv DBUS_SESSION_BUS_ADDRESS \
    --setenv PATH /usr/bin:/bin /app/AppRun "$@"
}
echo "== host paths visible inside sandbox (expect none):"
sandbox computerctrl-python -c 'import os; print([p for p in ("/usr/bin/env","/etc/os-release","/home","/run/current-system") if os.path.exists(p)])'
echo "== computerctrl --help"
sandbox computerctrl --help | head -5
echo "== font config"
sandbox computerctrl-python -c 'import os; print("FONTCONFIG_FILE", os.environ.get("FONTCONFIG_FILE","(unset)"))'
echo "== bundled Python + PyGObject"
sandbox computerctrl-python -c 'import sys, gi; gi.require_version("Gtk","3.0"); from gi.repository import Gtk, GLib; print(sys.version.split()[0], "gi", gi.__version__, "glib", GLib.MAJOR_VERSION, GLib.MINOR_VERSION)'
echo "== MCP initialize over stdio"
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"portability-test","version":"1"}}}' \
  | timeout 20 bash -c "$(declare -f sandbox); bundle='$bundle'; sandbox computerctrl-mcp" 2>/dev/null | head -c 400; echo
echo "== portability test complete"
