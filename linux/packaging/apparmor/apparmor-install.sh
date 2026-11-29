#!/bin/sh
# Install and load the ComputerCTRL AppArmor profile when AppArmor 4 is in use
# (Ubuntu 24.04+, recent openSUSE). Elsewhere this is a no-op. Never fails the
# package transaction.
src=/usr/share/computerctrl/apparmor/computerctrl
dst=/etc/apparmor.d/computerctrl
[ -f "$src" ] || exit 0
[ -d /etc/apparmor.d/abi ] && [ -e /etc/apparmor.d/abi/4.0 ] || exit 0
command -v apparmor_parser >/dev/null 2>&1 || exit 0
cp "$src" "$dst" 2>/dev/null || exit 0
if [ -d /sys/kernel/security/apparmor ]; then
  apparmor_parser -r -T -W "$dst" >/dev/null 2>&1 || true
fi
exit 0
