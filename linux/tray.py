#!/usr/bin/env python3
"""ComputerCtrl's per-user AppIndicator. Never authorizes by itself."""
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading

import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('AyatanaAppIndicator3', '0.1')
from gi.repository import AyatanaAppIndicator3 as AppIndicator, Gdk, Gio, GLib, Gtk

from app import find_icon_path, mcp_config_snippets
import settings_store
from wayland_input import SOCK, STATE_DIR, TOKEN_FILE

SERVICE = 'computerctrl-wayland.service'


def probe():
    """Read-only status; never starts a portal request."""
    try:
        token = Path(STATE_DIR, 'sock_token').read_text().strip()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.6)
            client.connect(SOCK)
            client.sendall((token + '\n["status"]').encode())
            chunks = []
            while part := client.recv(65536):
                chunks.append(part)
        reply = b''.join(chunks).decode()
        return json.loads(reply[3:]) if reply.startswith('ok ') else {}
    except (OSError, ValueError):
        return {}


class Tray(Gtk.Application):
    def __init__(self):
        super().__init__(application_id='org.teck.ComputerCtrl.Tray',
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.indicator = None
        self.busy = False
        self.polling = False
        self.killed = False
        self.needs_restart = False
        self._screen_signature = None
        self._last_icon_desc = None

    def do_activate(self):
        if self.indicator is not None:
            self.open_control_center()
            return
        self.hold()
        icon_file = find_icon_path('computerctrl-symbolic.svg')
        if icon_file is not None:
            self.indicator = AppIndicator.Indicator.new_with_path(
                'computerctrl',
                'computerctrl-symbolic',
                AppIndicator.IndicatorCategory.HARDWARE,
                str(icon_file.parent),
            )
            self._icon_name = 'computerctrl-symbolic'
        else:
            self.indicator = AppIndicator.Indicator.new(
                'computerctrl', 'computer-symbolic', AppIndicator.IndicatorCategory.HARDWARE
            )
            self._icon_name = 'computer-symbolic'
        self.indicator.set_title('ComputerCtrl')
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        menu = Gtk.Menu()

        def item(label, callback=None):
            entry = Gtk.MenuItem(label=label)
            if callback:
                entry.connect('activate', callback)
            else:
                entry.set_sensitive(False)
            menu.append(entry)
            return entry

        self.status_item = item('ComputerCtrl — checking…')
        item('Open Control Center…', self.open_control_center)
        menu.append(Gtk.SeparatorMenuItem())
        self.permission_item = item('Permission: checking…')
        self.capture_item = item('Capture: checking…')
        self.owner_item = item('Control: checking…')
        self.release_item = item('Release agent control', lambda *_: self.action('release'))
        self.recover_item = item('Recover capture', lambda *_: self.action('recover'))
        self.owner_lease_id = None
        self.screen_item = item('Shared screen: checking…')
        self.screen_choice = Gtk.MenuItem(label='Choose shared screen')
        menu.append(self.screen_choice)
        menu.append(Gtk.SeparatorMenuItem())
        self.start_item = item('Start screen access', lambda *_: self.action('restart' if self.killed or self.needs_restart else 'start'))
        self.stop_item = item('Stop screen access', lambda *_: self.action('stop'))
        self.forget_item = item('Forget saved permission', lambda *_: self.action('forget'))
        menu.append(Gtk.SeparatorMenuItem())
        self.allow_any_item = Gtk.CheckMenuItem(label='Allow control of any app')
        self.allow_any_item.connect('toggled', self._toggle_allow_any)
        menu.append(self.allow_any_item)
        self.login_item = Gtk.CheckMenuItem(label='Start screen access at login')
        self.login_item.connect('toggled', self._toggle_login)
        menu.append(self.login_item)
        item('Copy MCP configuration', self.copy_mcp_config)
        item('View service logs', self.show_logs)
        item('Quit menu', lambda *_: self.quit())
        menu.show_all()
        self.indicator.set_menu(menu)
        self._syncing = False
        self.refresh()
        GLib.timeout_add_seconds(3, self.refresh)

    def _toggle_login(self, item):
        if not self._syncing:
            self.action('enable' if item.get_active() else 'disable')

    def _toggle_allow_any(self, item):
        if not self._syncing:
            settings_store.update_settings({'allowAnyApplication': bool(item.get_active())})

    def open_control_center(self, *_):
        exe = shutil.which('computerctrl-app')
        if exe:
            cmd = [exe]
        else:
            candidate = Path(__file__).resolve().parents[2] / 'bin' / 'computerctrl-app'
            cmd = [str(candidate)] if candidate.exists() else [sys.executable, str(Path(__file__).resolve().with_name('app.py'))]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.dialog('ComputerCtrl', f'Could not launch Control Center: {exc}')

    def copy_mcp_config(self, *_):
        snippets = mcp_config_snippets()
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(snippets['json'], -1)
        clipboard.store()

    def action(self, verb, screen_index=None):
        if self.busy:
            return
        self.busy = True
        self.status_item.set_label('ComputerCtrl — updating…')

        def work():
            error = None
            try:
                if verb == 'release':
                    from control_client import cancel
                    cancel(self.owner_lease_id)
                    command = None
                elif verb in ('screen', 'recover'):
                    cli = shutil.which('computerctrl') or str(Path(__file__).resolve().parents[2]/'bin/computerctrl')
                    command = [cli, 'select-screen', str(screen_index)] if verb == 'screen' else [cli, 'recover-capture']
                else:
                    command = ['systemctl', '--user', 'stop' if verb == 'forget' else verb, SERVICE]
                if command:
                    subprocess.run(command, check=True, capture_output=True, text=True, timeout=20)
                if verb == 'forget':
                    Path(TOKEN_FILE).unlink(missing_ok=True)
            except (OSError, subprocess.SubprocessError) as exc:
                error = str(exc)
            GLib.idle_add(done, error)

        def done(error):
            self.busy = False
            if error:
                self.dialog('ComputerCtrl', error)
            self.refresh()
            return False

        threading.Thread(target=work, daemon=True).start()

    def refresh(self):
        if self.polling or self.busy:
            return True
        self.polling = True

        def work():
            status = probe()
            try:
                active = subprocess.run(['systemctl', '--user', 'is-active', SERVICE],
                                        check=False, capture_output=True, text=True, timeout=5).stdout.strip()
                enabled = subprocess.run(['systemctl', '--user', 'is-enabled', SERVICE],
                                         check=False, capture_output=True, text=True, timeout=5).stdout.strip() == 'enabled'
            except (OSError, subprocess.SubprocessError):
                active, enabled = 'unknown', False
            allow_any = bool(settings_store.load_settings().get('allowAnyApplication', True))
            GLib.idle_add(update, status, active, enabled, allow_any)

        def update(status, active, enabled, allow_any):
            self.polling = False
            self.killed = bool(status.get('killed'))
            self.needs_restart = bool(status.get('sessionRestartRequired'))
            ready = status.get('inputAuthorised', False)
            label = ('Emergency stop active' if status.get('killed') else
                     'Display changed — resume screen access' if self.needs_restart else
                     'Screen access active' if ready else
                     'Service status unavailable' if active == 'unknown' else
                     'Waiting for approval' if active in ('active', 'activating') else
                     'Screen access stopped')
            self.status_item.set_label(f'ComputerCtrl — {label}')
            self.permission_item.set_label('Permission: remembered' if Path(TOKEN_FILE).exists()
                                           else 'Permission: not saved')
            frame = status.get('frame') or {}
            owner = (status.get('control') or {}).get('owner')
            self.owner_lease_id = owner['leaseId'] if owner else None
            self.owner_item.set_label(f'Control: {owner["label"]} ({owner["expiresInMs"] // 1000}s)' if owner else 'Control: available')
            self.release_item.set_sensitive(bool(owner))
            self.recover_item.set_sensitive(ready and not owner and not self.needs_restart)
            self.capture_item.set_label('Capture: recovery needed' if status.get('captureRecoveryRequired') else 'Capture: idle — wakes on demand' if frame.get('captureMode') == 'idle'
                                        else 'Capture: active' if frame.get('running') else 'Capture: unavailable')
            screens = (status.get('sharedScreens') or {}).get('screens') or []
            selected = next((screen for screen in screens if screen['selected']), None)
            self.screen_item.set_label('Viewing: ' + selected['name'] if selected else 'Shared screen: none')
            self.screen_choice.set_visible(len(screens) > 1)
            signature = tuple((screen['index'],screen['name'],screen['selected']) for screen in screens)
            if signature != self._screen_signature:
                self._screen_signature = signature
                choices = Gtk.Menu()
                group = None
                for screen in screens:
                    choice = Gtk.RadioMenuItem.new_with_label_from_widget(group, screen['name'])
                    group = choice
                    choice.set_active(screen['selected'])
                    choice.connect('activate', lambda widget, index=screen['index']: self.action('screen', index) if widget.get_active() else None)
                    choices.append(choice)
                choices.show_all()
                self.screen_choice.set_submenu(choices)
            desc = f'ComputerCtrl — {label}'
            if desc != self._last_icon_desc:
                self._last_icon_desc = desc
                self.indicator.set_icon_full(self._icon_name, desc)
            self.start_item.set_label('Resume screen access' if self.killed or self.needs_restart else 'Start screen access')
            self.start_item.set_sensitive(self.killed or self.needs_restart or active not in ('active', 'activating'))
            self.stop_item.set_sensitive(active in ('active', 'activating'))
            self.forget_item.set_sensitive(Path(TOKEN_FILE).exists())
            self._syncing = True
            self.login_item.set_active(enabled)
            self.allow_any_item.set_active(allow_any)
            self._syncing = False
            return False

        threading.Thread(target=work, daemon=True).start()
        return True

    def dialog(self, title, message):
        dialog = Gtk.MessageDialog(text=title, secondary_text=message,
                                   buttons=Gtk.ButtonsType.CLOSE)
        dialog.connect('response', lambda widget, *_: widget.destroy())
        dialog.show_all()

    def show_logs(self, *_):
        def work():
            result = subprocess.run(['journalctl', '--user', '-u', SERVICE,
                                     '-n', '35', '--no-pager', '-o', 'cat'],
                                    check=False, capture_output=True, text=True, timeout=5)
            GLib.idle_add(self.dialog, 'ComputerCtrl service logs', result.stdout or result.stderr)
        threading.Thread(target=work, daemon=True).start()


def main(argv=None):
    return Tray().run(argv if argv is not None else sys.argv)


if __name__ == '__main__':
    raise SystemExit(main())
