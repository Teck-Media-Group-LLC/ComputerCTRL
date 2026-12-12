# ComputerCTRL 0.6.1 for Linux

ComputerCTRL lets AI agents observe your desktop, identify controls, operate
the keyboard and mouse, and verify results. Linux x86-64 binaries include Python,
Node.js, OCR tools, and runtime libraries; no separate Nix installation is needed.
Licensed under the Apache License 2.0 (see `LICENSE`).

**SAFETY: an agent can act with your logged-in account's privileges.** It may
delete files, send messages, expose secrets, or buy things. You are responsible
for what agents do. Use a separate desktop session and limited accounts, close
sensitive windows, supervise actions, and review irreversible operations. Stop
your MCP client or use the tray stop control to interrupt an agent. Stop the
Wayland service if using it. Screenshots and tool results can contain private
data; review your MCP client's data handling policy.

X11 is supported and **X11 has no consent prompt**. On Wayland, GNOME/KDE screen
and remote-input portal consent is required. **The wlroots input fallback also
has no input consent prompt**; it prints a notice when started. Approve only intended screens and
devices. Your host must supply a working session bus, PipeWire, and compatible
portals. Desktop capabilities vary. Saved permission is revocable and does not
approve each action. Pointer coordinates refer to the selected capture stream.

Every format requires a Linux kernel permitting unprivileged user/mount
namespaces; some hardened systems disable these. Kernel, desktop services,
compositor, and drivers come from the host. OpenGL/driver compatibility must
be checked on your desktop.

**Ubuntu 23.10 and later** restrict user namespaces through AppArmor. The
`.deb` and `.rpm` packages install an AppArmor profile for
`/opt/computerctrl/AppDir/AppRun` automatically. On those systems, prefer the
`.deb`. The AppImage and `.tar.gz` run there only if unprivileged user
namespaces are allowed system-wide (`sudo sysctl
kernel.apparmor_restrict_unprivileged_userns=0`), which relaxes an Ubuntu
hardening measure for every program; make that choice deliberately.

## Install

Download binaries and SHA256SUMS from the operator's binary release channel.
Check with `sha256sum --check --ignore-missing SHA256SUMS`.

AppImage:

```sh
chmod +x computerctrl-0.6.1-x86_64.AppImage
./computerctrl-0.6.1-x86_64.AppImage --help
./computerctrl-0.6.1-x86_64.AppImage computerctrl-tray
```

Normal AppImage mounting needs FUSE. Without FUSE:

```sh
./computerctrl-0.6.1-x86_64.AppImage --appimage-extract-and-run --help
./computerctrl-0.6.1-x86_64.AppImage --appimage-extract-and-run computerctrl-mcp
```

Ubuntu, Pop!_OS, Debian, Linux Mint: `sudo apt install ./computerctrl_0.6.1_amd64.deb`.
Fedora: `sudo dnf install ./computerctrl-0.6.1-1.x86_64.rpm`.
Arch, Omarchy, Manjaro, EndeavourOS: `sudo pacman -U computerctrl-0.6.1-1-x86_64.pkg.tar.zst`.
NixOS: use the AppImage (it carries its own runtime and does not depend on
FHS paths), or the tar archive's `./install.sh` into `~/.local`.

Tar archive:

```sh
tar -xzf computerctrl-0.6.1-x86_64.tar.gz
cd computerctrl-0.6.1
./install.sh
# Or install under /opt/computerctrl:
sudo ./install.sh --system
```

Local installs use `~/.local`; ensure `~/.local/bin` is on PATH. Deb/rpm/tar
installs use an extracted AppDir and need no FUSE. User service units are
installed without automatically enabling `computerctrl-wayland.service` (which
requests screen/input consent). `linux/tools/install-nixos-user.sh` enables the
passive `computerctrl-tray.service` by default; pass `--no-enable` to skip that.
Open `computerctrl-app` for the desktop settings and permissions manager, start
`computerctrl-tray`, or explicitly run
`systemctl --user start computerctrl-tray.service`.
`computerctrl-wayland daemon` starts a portal session and may request consent.

## Compatibility

| Distribution | Package | Install + launch tested | Wayland input |
| --- | --- | --- | --- |
| Ubuntu 22.04 / 24.04 | `.deb` | Yes (24.04 base image) | GNOME RemoteDesktop portal |
| Pop!_OS 22.04 / 24.04 | `.deb` | Via Ubuntu 24.04 | 22.04 GNOME: portal. 24.04 COSMIC: portal on COSMIC 1.6 or later |
| Fedora | `.rpm` | Yes (Fedora 44 base image) | GNOME / KDE RemoteDesktop portal |
| Arch | `.pkg.tar.zst` | Yes (Arch bootstrap image) | GNOME/KDE portal; Sway/wlroots fallback |
| Omarchy (Hyprland) | `.pkg.tar.zst` | Via Arch | wlroots virtual pointer/keyboard + grim fallback (same protocols as the Sway test; not yet run on a live Hyprland session) |
| Sway / wlroots | Distro package | Headless Sway integration test passes | wlroots virtual pointer/keyboard + grim fallback |
| NixOS | AppImage | Yes (built and run on NixOS) | Depends on desktop |

"Install + launch tested" means the package installs with the distribution's
own package manager into its official minimal image and `computerctrl`, the
bundled Python/GTK stack and the MCP server start as an unprivileged user.
Screen capture and input on each live desktop depend on its portals.

Wayland keeps RemoteDesktop as the primary input backend. With
`COMPUTERCTRL_WAYLAND_INPUT=auto` (default), an absent or explicitly unsupported
RemoteDesktop interface permits fallback only when the compositor advertises
both virtual pointer and virtual keyboard managers. Portal cancellation,
permission denial, timeout and unspecified errors do not trigger fallback.
`COMPUTERCTRL_WAYLAND_INPUT=portal` requires the portal;
`COMPUTERCTRL_WAYLAND_INPUT=wlroots` explicitly selects virtual input.
`computerctrl status` reports `inputBackend`, `captureBackend`, and `killHotkey`;
MCP status also exposes the active input backend. X11 sessions use xdotool.

On Hyprland/Omarchy and Sway, capture first tries a standalone ScreenCast
session. A selected stream must identify its logical output unambiguously;
otherwise capture uses bundled grim over the full output layout at scale 1.
Public pointer coordinates always refer to the selected screenshot pixels.
ScreenCast pixels are scaled into the output's logical rectangle; grim pixels
are logical units relative to the full layout's top-left corner (even if a
monitor has a negative origin). xdg-output logical geometry handles fractional
scale and rotated monitors. Without xdg-output, wl_output integer scale/mode
geometry is used; fractional scaling then needs compositor validation. Empty
spaces between monitors are part of the screenshot; target actual outputs.
Display-layout changes revoke the control lease and require capture recovery
and a fresh observation. ScreenCast geometry changes require restarting screen
access. The virtual keyboard uploads its own XKB map, so typing Unicode and
named-key chords is independent of the user's configured keyboard layout.
Applications still decide how they interpret keysyms and Unicode input.

The fallback uses the same daemon session lock, agent control leases, HUD and
kill latch; start `computerctrl-wayland daemon` before using it (wlroots
one-shot input is refused). Xwayland hotkey grabs cover Xwayland windows only. Native
GlobalShortcuts availability varies; `killHotkey.nativeWayland` is `pending`,
`bound` or `unavailable`, and unavailable/unconfirmed coverage prints a warning.
The HUD uses bundled Tk through Xwayland; `hud.running` reports whether its
process is alive, and startup failures appear in the daemon log. Compositors
without Xwayland need the tray or a native compositor binding for stopping.
For a native compositor kill chord,
add a binding yourself (use the installed command's absolute path if needed):

```text
# Sway config
bindsym Ctrl+Shift+Mod1+c exec computerctrl-hud kill
# Hyprland config
bind = CTRL SHIFT ALT, C, exec, computerctrl-hud kill
```

Source builds generate Python bindings from the pinned `wlr-protocols` XMLs
(virtual pointer under unstable, virtual keyboard under misc) and
`wayland-protocols` xdg-output. `pywayland` and grim are bundled. A pip install
with the `wlroots` extra also needs these generated `computerctrl_protocols`
bindings on PYTHONPATH; the Nix package supplies them automatically.

Offline and isolated integration checks (run from the repository root; on
default NixOS add `--extra-experimental-features 'nix-command flakes'` if flakes
are not enabled in `nix.conf`):

```sh
python3 linux/tools/selftest_wlroots.py
nix build path:./linux --out-link /tmp/computerctrl-wlroots-result
nix develop path:./linux#wlroots-test --command env \
  COMPUTERCTRL_PYTHON=/tmp/computerctrl-wlroots-result/bin/computerctrl-python \
  bash linux/tools/test_wlroots_headless.sh
```

The headless test uses two outputs, a negative origin and integer scaling, a
German compositor keyboard configuration, and a native event-recording client.
It asserts movement, all three buttons, Unicode text, named keys, modifiers,
scroll, drag, lease/kill enforcement, and a 1120×600 grim screenshot. It does
not use the host desktop or portal bus. Hyprland and live fractional-scale
behavior still require validation on those compositors.

## Commands

| Command | Purpose |
| --- | --- |
| `computerctrl` | Desktop observation/actions; start with `--help` |
| `computerctrl-mcp` | MCP server over standard input/output |
| `computerctrl-wayland` | Portal helper; `daemon` starts a session |
| `computerctrl-tray` | Tray menu and quick session controls |
| `computerctrl-app` | Desktop Control Center for permissions, app allowlist, settings, MCP setup, and logs |
| `computerctrl-glow` | Click-through spectrum edge glow overlay while an agent actively controls the screen |
| `computerctrl-hud` | On-screen control indicator |
| `computerctrl-worker` | Persistent worker used by the adapter |
| `computerctrl-python` | Bundled Python interpreter for helpers |

The AppImage accepts any command name above as its first argument; for example
`./computerctrl-0.6.1-x86_64.AppImage computerctrl status`. Without a command
name it runs `computerctrl`. Symlinks named for a command dispatch through the
AppImage runtime's `$ARGV0`.

Video preview (`computerctrl play`) uses `ffplay`, which is not bundled. Install
your distribution's `ffmpeg` package if you want it; everything else works
without it.

## MCP clients

For Claude Desktop or another client accepting `mcpServers`, add this entry
and restart the client. Use an absolute path if its PATH omits your installation.

```json
{
  "mcpServers": {
    "computerctrl": {
      "command": "computerctrl-mcp",
      "args": []
    }
  }
}
```

For Claude Code: `claude mcp add --transport stdio computerctrl -- computerctrl-mcp`.
For AppImage, set `command` to its absolute path and `args` to
`["--appimage-extract-and-run", "computerctrl-mcp"]`.
`computer_status` checks capabilities passively. Authorize input only when
needed; authorization and agent ownership are separate steps.

## Acceptable use

No anti-cheat evasion or game botting. Do not automate accounts, systems, or
communications without their owner's permission. Respect service terms and
privacy.

## Uninstall

Stop clients and active user services, then disable units if you enabled them:

```sh
systemctl --user stop computerctrl-tray.service computerctrl-wayland.service
systemctl --user disable computerctrl-tray.service computerctrl-wayland.service
```

Deb: `sudo apt remove computerctrl`. RPM: `sudo dnf remove computerctrl`.
Arch: `sudo pacman -R computerctrl`.
Tar: `./uninstall.sh` from the extracted archive (or
`sudo ./uninstall.sh --system` for a system install). After package removal run
`systemctl --user daemon-reload`. AppImage: delete the image and your symlinks.
Private state remains under `${XDG_STATE_HOME:-~/.local/state}/computerctrl`;
remove it yourself if no longer needed. Revoke portal grants in desktop settings.

## License

Licensed under the [Apache License 2.0](LICENSE). Third-party license rights
remain intact; see `THIRD_PARTY_NOTICES.md` and `licenses.json` included in
binary packages.
