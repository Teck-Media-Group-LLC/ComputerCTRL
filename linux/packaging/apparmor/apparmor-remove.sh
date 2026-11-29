#!/bin/sh
# Unload and remove the ComputerCTRL AppArmor profile on package removal.
dst=/etc/apparmor.d/computerctrl
[ -f "$dst" ] || exit 0
if command -v apparmor_parser >/dev/null 2>&1 && [ -d /sys/kernel/security/apparmor ]; then
  apparmor_parser -R "$dst" >/dev/null 2>&1 || true
fi
rm -f "$dst"
exit 0
