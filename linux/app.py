#!/usr/bin/env python3
"""ComputerCtrl Control Center — warm-neutral Cupertino GTK3 desktop app."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading

# Resolve sibling modules when invoked directly or through a symlink.
_HERE = os.path.dirname(os.path.realpath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import settings_store

WAYLAND_SERVICE = 'computerctrl-wayland.service'
TRAY_SERVICE = 'computerctrl-tray.service'
APP_ID = 'org.teck.ComputerCtrl'


def read_version() -> str:
    here = Path(_HERE)
    for candidate in (here / 'VERSION', here.parent / 'VERSION'):
        try:
            text = candidate.read_text(encoding='utf-8').strip()
            if text:
                return text
        except OSError:
            continue
    return '0.6.1'


def find_icon_path(name: str = 'computerctrl.svg') -> Path | None:
    here = Path(_HERE)
    candidates = [
        here / 'desktop' / name,
        here.parent / 'desktop' / name,
        here.parents[1] / 'share' / 'icons' / 'hicolor' / 'scalable' / 'apps' / name,
        Path.home() / '.local' / 'share' / 'icons' / 'hicolor' / 'scalable' / 'apps' / name,
        Path('/usr/share/icons/hicolor/scalable/apps') / name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _control_paths() -> tuple[str, str, str]:
    from wayland_input import SOCK, STATE_DIR, TOKEN_FILE
    return SOCK, STATE_DIR, TOKEN_FILE


def probe_daemon(timeout: float = 0.6) -> dict:
    """Read-only daemon status probe; never starts a portal consent prompt."""
    sock_path, state_dir, _ = _control_paths()
    try:
        token = Path(state_dir, 'sock_token').read_text(encoding='utf-8').strip()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(sock_path)
            client.sendall((token + '\n["status"]').encode('utf-8'))
            client.shutdown(socket.SHUT_WR)
            chunks = []
            while part := client.recv(65536):
                chunks.append(part)
        reply = b''.join(chunks).decode('utf-8', errors='replace')
        return json.loads(reply[3:]) if reply.startswith('ok ') else {}
    except (OSError, ValueError):
        return {}


def send_daemon_command(argv: list[str], timeout: float = 2.0) -> dict:
    """Send an authenticated command to the running Wayland daemon."""
    sock_path, state_dir, _ = _control_paths()
    token = Path(state_dir, 'sock_token').read_text(encoding='utf-8').strip()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(sock_path)
        client.sendall((token + '\n' + json.dumps(argv)).encode('utf-8'))
        client.shutdown(socket.SHUT_WR)
        chunks = []
        while part := client.recv(65536):
            chunks.append(part)
    reply = b''.join(chunks).decode('utf-8', errors='replace')
    if not reply.startswith('ok '):
        raise RuntimeError(reply.strip() or 'Daemon closed without a reply')
    return json.loads(reply[3:])


def detect_mcp_command() -> str:
    """Return the best path to computerctrl-mcp for MCP client snippets."""
    found = shutil.which('computerctrl-mcp')
    if found:
        return found
    candidate = Path(__file__).resolve().parents[2] / 'bin' / 'computerctrl-mcp'
    if candidate.exists():
        return str(candidate)
    local = Path.home() / '.local' / 'bin' / 'computerctrl-mcp'
    if local.exists():
        return str(local)
    return 'computerctrl-mcp'


def mcp_config_snippets(command: str | None = None) -> dict[str, str]:
    cmd = command or detect_mcp_command()
    json_cfg = json.dumps(
        {'mcpServers': {'computerctrl': {'command': cmd, 'args': []}}},
        indent=2,
    )
    cli_cfg = f'claude mcp add --transport stdio computerctrl -- {cmd}'
    toml_cfg = f'[mcp_servers.computerctrl]\ncommand = "{cmd}"\n'
    return {'command': cmd, 'json': json_cfg, 'claudeCli': cli_cfg, 'toml': toml_cfg}


def detect_running_apps() -> list[str]:
    """Return deduplicated names of currently visible desktop applications via AT-SPI."""
    try:
        from accessibility_health import status as a11y_status
        if not a11y_status().get('available'):
            return []
        import desktop_accessibility as a11y
        view = a11y.snapshot(windows_only=True, budget=0.8)
    except (ImportError, OSError, RuntimeError, ValueError):
        return []
    seen: dict[str, str] = {}
    for win in view.get('windows') or []:
        app = settings_store.normalize_app_name(win.get('app') or win.get('name'))
        if not app:
            continue
        low = app.casefold()
        if low in ('gnome-shell', 'computerctrl', 'computerctrl-app', 'app.py', 'tray.py'):
            continue
        seen.setdefault(low, app)
    return sorted(seen.values(), key=str.casefold)


def format_status_summary(status: dict, service_active: str) -> tuple[str, str, str]:
    """Return (headline, detail, severity) for the Overview hero banner."""
    killed = bool(status.get('killed'))
    restart = bool(status.get('sessionRestartRequired'))
    ready = bool(status.get('inputAuthorised'))
    owner = (status.get('control') or {}).get('owner')
    if killed:
        return (
            'Emergency stop active',
            'All desktop input is blocked until you clear the emergency stop or resume screen access.',
            'error',
        )
    if restart:
        return (
            'Display configuration changed',
            'Resume screen access to rebind capture and input to the updated display layout.',
            'warning',
        )
    if owner and ready:
        remaining = max(0, int(owner.get('expiresInMs', 0)) // 1000)
        return (
            f'Controlling desktop — {owner.get("label", "Agent")}',
            f'Active control lease ({remaining}s remaining). Press Ctrl+Shift+Alt+C or click Release to interrupt.',
            'active',
        )
    if ready:
        backend = status.get('inputBackend', 'portal')
        return (
            'Ready for local agents',
            f'Screen access is active ({backend} backend). Agents must still claim a control lease before acting.',
            'ok',
        )
    if service_active in ('active', 'activating'):
        return (
            'Waiting for desktop approval',
            'Approve the GNOME/KDE screen sharing and remote interaction prompt to finish connecting.',
            'warning',
        )
    return (
        'Screen access stopped',
        'Start screen access when you are ready for an MCP client to observe or operate your desktop.',
        'idle',
    )


def _run_systemctl(*args: str, timeout: float = 6.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['systemctl', '--user', *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _service_state(unit: str) -> tuple[str, bool]:
    try:
        active = _run_systemctl('is-active', unit, timeout=4.0).stdout.strip() or 'inactive'
        enabled = _run_systemctl('is-enabled', unit, timeout=4.0).stdout.strip() == 'enabled'
        return active, enabled
    except (OSError, subprocess.SubprocessError):
        return 'unknown', False


def _format_timestamp(ms: int | None) -> str:
    if not ms:
        return ''
    try:
        return datetime.fromtimestamp(ms / 1000.0).strftime('%H:%M:%S')
    except (OSError, OverflowError, ValueError):
        return ''


# Warm neutral Cupertino palette with muted pastel accents
THEMES = {
    'light': {
        'canvas': '#f4f4f0',
        'page': '#f7f7f4',
        'surface': '#fbfbfa',
        'raised': '#ffffff',
        'hover': '#efefeb',
        'rule': 'rgba(29, 29, 31, 0.08)',
        'ink': '#1d1d1f',
        'body': '#3f3d39',
        'secondary': '#6f6d67',
        'muted': '#8a877f',
        'shadow': '0 1px 4px rgba(29, 29, 31, 0.06)',
        'info_fg': '#5272a0',
        'info_bg': '#ebf0f7',
        'warn_fg': '#8f5c00',
        'warn_bg': '#faf2e1',
        'danger_fg': '#b3261e',
        'danger_bg': '#fbedeb',
        'danger_bg_strong': '#f6dfdc',
        'danger_hover': '#961e18',
        'code_bg': '#f4f4f0',
    },
    'dark': {
        'canvas': '#121315',
        'page': '#151618',
        'surface': '#1a1b1e',
        'raised': '#222428',
        'hover': '#2a2c31',
        'rule': 'rgba(255, 255, 255, 0.07)',
        'ink': '#f1f1ef',
        'body': '#d3d2cd',
        'secondary': '#a8a69f',
        'muted': '#84827b',
        'shadow': '0 1px 4px rgba(0, 0, 0, 0.28)',
        'info_fg': '#8fb4e8',
        'info_bg': '#1c2432',
        'warn_fg': '#e0b36c',
        'warn_bg': '#2a2216',
        'danger_fg': '#e5736c',
        'danger_bg': '#2c1b1a',
        'danger_bg_strong': '#3b2321',
        'danger_hover': '#961e18',
        'code_bg': '#17181b',
    },
}

ACCENTS = {
    ('light', 'tiffany'): {'soft': '#e7f1ef', 'soft_hover': '#cfe0dd', 'primary': '#2f8079', 'primary_hover': '#276b65', 'fg': '#276b65'},
    ('dark', 'tiffany'): {'soft': '#1f3331', 'soft_hover': '#2c4a47', 'primary': '#3a8b83', 'primary_hover': '#4c8680', 'fg': '#8ad0c8'},
    ('light', 'periwinkle'): {'soft': '#e7eef8', 'soft_hover': '#cddaf0', 'primary': '#4a6fa8', 'primary_hover': '#3a598a', 'fg': '#3a598a'},
    ('dark', 'periwinkle'): {'soft': '#202a3d', 'soft_hover': '#2d3d5a', 'primary': '#5e84c4', 'primary_hover': '#6f94cf', 'fg': '#9cb9e8'},
    ('light', 'sage'): {'soft': '#e8f1e6', 'soft_hover': '#cde0c9', 'primary': '#4b7a45', 'primary_hover': '#3b6336', 'fg': '#3b6336'},
    ('dark', 'sage'): {'soft': '#213020', 'soft_hover': '#30472e', 'primary': '#62945b', 'primary_hover': '#76a870', 'fg': '#9ec998'},
    ('light', 'ink'): {'soft': '#ecece9', 'soft_hover': '#d6d6d1', 'primary': '#2b2b2e', 'primary_hover': '#1d1d1f', 'fg': '#1d1d1f'},
    ('dark', 'ink'): {'soft': '#2b2d31', 'soft_hover': '#3d4046', 'primary': '#464952', 'primary_hover': '#5a5e69', 'fg': '#e5e6ea'},
}


def build_css(theme: str = 'light', accent: str = 'tiffany') -> bytes:
    t = THEMES.get(theme, THEMES['light'])
    a = ACCENTS.get((theme, accent), ACCENTS[('light', 'tiffany')])
    css = f"""
window.cc-window,
window.cc-window decoration {{
    background-color: {t['page']};
    color: {t['ink']};
    font-family: "Inter", "Cantarell", "DejaVu Sans", sans-serif;
    font-size: 13px;
}}

headerbar.cc-header {{
    background-color: {t['surface']};
    background-image: none;
    color: {t['ink']};
    border-bottom: 1px solid {t['rule']};
    box-shadow: none;
    min-height: 44px;
    padding: 0 10px;
}}
headerbar.cc-header .title {{
    color: {t['ink']};
    font-weight: 600;
    font-size: 13px;
}}
headerbar.cc-header .subtitle {{
    color: {t['muted']};
    font-size: 11px;
}}

/* Left navigation rail */
.cc-rail {{
    background-color: {t['surface']};
    border-right: 1px solid {t['rule']};
}}
.cc-brand-title {{
    color: {t['ink']};
    font-size: 14.5px;
    font-weight: 700;
}}
.cc-brand-ver {{
    background-color: {t['hover']};
    color: {t['muted']};
    border-radius: 999px;
    padding: 1px 7px;
    font-size: 10px;
    font-weight: 600;
}}
.cc-rail-section {{
    color: {t['muted']};
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.7px;
}}
button.cc-nav-btn {{
    background-color: transparent;
    background-image: none;
    border: none;
    box-shadow: none;
    border-radius: 8px;
    padding: 7px 10px;
    color: {t['body']};
    font-size: 12.5px;
    font-weight: 500;
    min-height: 22px;
}}
button.cc-nav-btn:hover {{
    background-color: {t['hover']};
    color: {t['ink']};
}}
button.cc-nav-btn.cc-nav-active {{
    background-color: {a['soft']};
    color: {a['fg']};
    font-weight: 600;
}}
.cc-nav-badge {{
    background-color: {t['hover']};
    color: {t['muted']};
    border-radius: 999px;
    padding: 1px 7px;
    font-size: 10px;
    font-weight: 600;
}}
button.cc-nav-btn.cc-nav-active .cc-nav-badge {{
    background-color: {t['raised']};
    color: {a['fg']};
}}
.cc-nav-badge-warn {{
    background-color: {t['warn_bg']};
    color: {t['warn_fg']};
}}

/* 4-column top KPI strip */
.cc-kpi-strip {{
    background-color: {t['surface']};
    border-bottom: 1px solid {t['rule']};
}}
.cc-kpi-cell {{
    padding: 10px 16px;
}}
.cc-kpi-sep {{
    border-right: 1px solid {t['rule']};
}}
.cc-kpi-label {{
    color: {t['muted']};
    font-size: 10.5px;
    font-weight: 600;
}}
.cc-kpi-val {{
    color: {t['ink']};
    font-size: 16px;
    font-weight: 700;
}}
.cc-kpi-sub {{
    color: {t['muted']};
    font-size: 10.5px;
}}

/* Main workspace & borderless elevated Cupertino cards */
.cc-workspace {{
    background-color: {t['page']};
}}
.cc-card {{
    background-color: {t['raised']};
    border-radius: 11px;
    border: 1px solid {t['rule']};
    box-shadow: {t['shadow']};
    padding: 15px 18px;
}}
.cc-card-soft {{
    background-color: {a['soft']};
    border-radius: 11px;
    border: none;
    padding: 14px 18px;
}}
.cc-card-warn {{
    background-color: {t['warn_bg']};
    border-radius: 11px;
    border: none;
    padding: 14px 18px;
}}
.cc-card-danger {{
    background-color: {t['danger_bg']};
    border-radius: 11px;
    border: none;
    padding: 14px 18px;
}}

.cc-title {{
    color: {t['ink']};
    font-size: 16px;
    font-weight: 700;
}}
.cc-section {{
    color: {t['ink']};
    font-size: 13px;
    font-weight: 700;
}}
.cc-body {{
    color: {t['body']};
    font-size: 12.5px;
}}
.cc-muted {{
    color: {t['secondary']};
    font-size: 11.5px;
}}

/* Soft pill tags */
.cc-tag {{
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 10.5px;
    font-weight: 600;
}}
.cc-tag-ok {{
    background-color: {a['soft']};
    color: {a['fg']};
}}
.cc-tag-info {{
    background-color: {t['info_bg']};
    color: {t['info_fg']};
}}
.cc-tag-warn {{
    background-color: {t['warn_bg']};
    color: {t['warn_fg']};
}}
.cc-tag-danger {{
    background-color: {t['danger_bg']};
    color: {t['danger_fg']};
}}
.cc-tag-muted {{
    background-color: {t['hover']};
    color: {t['secondary']};
}}

/* Buttons (borderless + soft elevation) */
button.cc-btn {{
    background-color: {t['raised']};
    background-image: none;
    color: {t['body']};
    border: 1px solid {t['rule']};
    box-shadow: {t['shadow']};
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 600;
    min-height: 24px;
}}
button.cc-btn:hover {{
    background-color: {t['hover']};
    color: {t['ink']};
}}
button.cc-btn:disabled {{
    opacity: 0.42;
}}

button.cc-btn-primary {{
    background-color: {a['primary']};
    background-image: none;
    color: #ffffff;
    border: none;
    box-shadow: none;
    border-radius: 7px;
    padding: 5px 13px;
    font-size: 12px;
    font-weight: 600;
    min-height: 24px;
}}
button.cc-btn-primary:hover {{
    background-color: {a['primary_hover']};
    color: #ffffff;
}}
button.cc-btn-primary:disabled {{
    opacity: 0.42;
}}

button.cc-btn-soft {{
    background-color: {a['soft']};
    background-image: none;
    color: {a['fg']};
    border: none;
    box-shadow: none;
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 600;
    min-height: 24px;
}}
button.cc-btn-soft:hover {{
    background-color: {a['soft_hover']};
    color: {a['fg']};
}}
button.cc-btn-soft:disabled {{
    opacity: 0.42;
}}

button.cc-btn-danger {{
    background-color: {t['danger_fg']};
    background-image: none;
    color: #ffffff;
    border: none;
    box-shadow: none;
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 600;
    min-height: 24px;
}}
button.cc-btn-danger:hover {{
    background-color: {t['danger_hover']};
    color: #ffffff;
}}
button.cc-btn-danger:disabled {{
    opacity: 0.42;
}}

button.cc-btn-danger-soft {{
    background-color: {t['danger_bg']};
    background-image: none;
    color: {t['danger_fg']};
    border: none;
    box-shadow: none;
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 600;
    min-height: 24px;
}}
button.cc-btn-danger-soft:hover {{
    background-color: {t['danger_bg_strong']};
    color: {t['danger_fg']};
}}
button.cc-btn-danger-soft:disabled {{
    opacity: 0.42;
}}

/* Inputs, lists, and monospace views */
entry.cc-entry {{
    background-color: {t['hover']};
    color: {t['ink']};
    border: 1px solid {t['rule']};
    border-radius: 7px;
    padding: 5px 10px;
    box-shadow: none;
}}
entry.cc-entry:focus {{
    background-color: {t['raised']};
    border-color: {a['primary']};
}}
list.cc-list, list.cc-list row {{
    background-color: transparent;
    color: {t['ink']};
}}
.cc-list-row {{
    padding: 6px 8px;
    border-radius: 7px;
}}
.cc-list-row:hover {{
    background-color: {t['hover']};
}}
textview.cc-mono, textview.cc-mono text {{
    background-color: {t['code_bg']};
    color: {t['ink']};
    font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace;
    font-size: 11px;
}}
.cc-code-frame {{
    border: 1px solid {t['rule']};
    border-radius: 8px;
    background-color: {t['code_bg']};
}}
switch:checked {{
    background-color: {a['primary']};
    border-color: {a['primary']};
}}
"""
    return css.encode('utf-8')


def build_application():
    import gi
    gi.require_version('Gdk', '3.0')
    gi.require_version('GdkPixbuf', '2.0')
    gi.require_version('Gtk', '3.0')
    from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

    class ControlCenterWindow(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title='ComputerCtrl')
            self.get_style_context().add_class('cc-window')
            self.set_default_size(1040, 720)
            self.set_size_request(820, 560)
            self.set_position(Gtk.WindowPosition.CENTER)

            icon_path = find_icon_path('computerctrl.svg')
            if icon_path is not None:
                try:
                    self.set_icon_from_file(str(icon_path))
                except GLib.Error:
                    pass

            self._busy = False
            self._polling = False
            self._syncing = False
            self._killed = False
            self._needs_restart = False
            self._owner_lease_id = None
            self._screen_signature = None
            self._screen_indices: list[int] = []
            self._timer_id = None
            self._css_provider = None
            self._nav_buttons: dict[str, Gtk.Button] = {}
            self._active_page = 'overview'

            cfg = settings_store.load_settings()
            self._apply_theme(cfg.get('uiTheme', 'light'), cfg.get('uiAccent', 'tiffany'))
            self._build_ui()
            self.connect('destroy', self._on_destroy)
            self._load_settings_into_ui()
            self.refresh()
            self._timer_id = GLib.timeout_add_seconds(3, self.refresh)

        def _apply_theme(self, theme: str, accent: str):
            screen = Gdk.Screen.get_default()
            if screen is None:
                return
            if self._css_provider is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            provider = Gtk.CssProvider()
            provider.load_from_data(build_css(theme, accent))
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            self._css_provider = provider
            gtk_settings = Gtk.Settings.get_default()
            if gtk_settings is not None:
                gtk_settings.set_property('gtk-application-prefer-dark-theme', theme == 'dark')

        def _on_destroy(self, *_):
            if self._timer_id is not None:
                GLib.source_remove(self._timer_id)
                self._timer_id = None

        def _styled_button(self, label: str, style: str = 'cc-btn', callback=None) -> Gtk.Button:
            btn = Gtk.Button(label=label)
            btn.get_style_context().add_class(style)
            if callback is not None:
                btn.connect('clicked', callback)
            return btn

        def _make_label(self, text: str, *, css: str | None = None, wrap: bool = True) -> Gtk.Label:
            lbl = Gtk.Label(label=text)
            lbl.set_xalign(0.0)
            if wrap:
                lbl.set_line_wrap(True)
                lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            if css:
                for cls in css.split():
                    lbl.get_style_context().add_class(cls)
            return lbl

        def _make_card(self, css_class: str = 'cc-card') -> Gtk.Box:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.get_style_context().add_class(css_class)
            return card

        def _set_tag(self, label: Gtk.Label, text: str, kind: str):
            ctx = label.get_style_context()
            for cls in ('cc-tag-ok', 'cc-tag-info', 'cc-tag-warn', 'cc-tag-danger', 'cc-tag-muted'):
                ctx.remove_class(cls)
            ctx.add_class('cc-tag')
            ctx.add_class({
                'ok': 'cc-tag-ok',
                'info': 'cc-tag-info',
                'warn': 'cc-tag-warn',
                'danger': 'cc-tag-danger',
            }.get(kind, 'cc-tag-muted'))
            label.set_text(text)

        def _build_ui(self):
            header = Gtk.HeaderBar()
            header.get_style_context().add_class('cc-header')
            header.set_show_close_button(True)
            header.set_title('ComputerCtrl')
            header.set_subtitle('Desktop Control & Permissions')
            self.header = header
            self.set_titlebar(header)

            refresh_btn = self._styled_button('Refresh', 'cc-btn', lambda *_: self.refresh(force_logs=True))
            header.pack_end(refresh_btn)

            root_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

            # ---- Left Navigation Rail ---------------------------------------
            rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            rail.get_style_context().add_class('cc-rail')
            rail.set_size_request(220, -1)

            brand_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
            brand_box.set_margin_top(14)
            brand_box.set_margin_bottom(12)
            brand_box.set_margin_start(14)
            brand_box.set_margin_end(12)
            icon_path = find_icon_path('computerctrl.svg')
            if icon_path is not None:
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(icon_path), 28, 28, True)
                    brand_box.pack_start(Gtk.Image.new_from_pixbuf(pb), False, False, 0)
                except GLib.Error:
                    pass
            brand_box.pack_start(self._make_label('ComputerCtrl', css='cc-brand-title', wrap=False), False, False, 0)
            ver_lbl = self._make_label(f'v{read_version()}', css='cc-brand-ver', wrap=False)
            ver_lbl.set_valign(Gtk.Align.CENTER)
            brand_box.pack_end(ver_lbl, False, False, 0)
            rail.pack_start(brand_box, False, False, 0)

            nav_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            nav_box.set_margin_start(10)
            nav_box.set_margin_end(10)
            nav_box.set_margin_top(4)

            def add_section(text: str):
                lbl = self._make_label(text, css='cc-rail-section', wrap=False)
                lbl.set_margin_top(10)
                lbl.set_margin_bottom(2)
                lbl.set_margin_start(8)
                nav_box.pack_start(lbl, False, False, 0)

            self._nav_badges: dict[str, Gtk.Label] = {}

            def add_nav(page_id: str, title: str, icon_name: str, badge_text: str = ''):
                btn = Gtk.Button()
                btn.get_style_context().add_class('cc-nav-btn')
                inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
                img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
                inner.pack_start(img, False, False, 0)
                lbl = self._make_label(title, wrap=False)
                inner.pack_start(lbl, True, True, 0)
                badge = self._make_label(badge_text, css='cc-nav-badge', wrap=False)
                badge.set_no_show_all(True)
                if badge_text:
                    badge.show()
                inner.pack_end(badge, False, False, 0)
                btn.add(inner)
                btn.connect('clicked', lambda _b, pid=page_id: self._select_page(pid))
                nav_box.pack_start(btn, False, False, 0)
                self._nav_buttons[page_id] = btn
                self._nav_badges[page_id] = badge

            add_section('CONTROL')
            add_nav('overview', 'Overview', 'computer-symbolic')
            add_nav('apps', 'App Permissions', 'security-high-symbolic')
            add_section('CONFIGURE')
            add_nav('settings', 'Settings & MCP', 'preferences-system-symbolic')
            add_nav('logs', 'Activity & Logs', 'document-open-recent-symbolic')

            rail.pack_start(nav_box, True, True, 0)

            # Rail footer (quick status, emergency stop, theme toggle)
            foot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
            foot.set_margin_start(12)
            foot.set_margin_end(12)
            foot.set_margin_bottom(14)
            foot.set_margin_top(8)

            self.rail_status_pill = self._make_label('Checking…', css='cc-tag cc-tag-muted', wrap=False)
            self.rail_status_pill.set_halign(Gtk.Align.START)
            foot.pack_start(self.rail_status_pill, False, False, 0)

            self.rail_kill_btn = self._styled_button(
                'Emergency Stop', 'cc-btn-danger-soft', lambda *_: self._on_emergency_stop()
            )
            foot.pack_start(self.rail_kill_btn, False, False, 0)

            self.theme_toggle_btn = self._styled_button(
                'Switch to Dark Mode', 'cc-btn', lambda *_: self._toggle_theme()
            )
            foot.pack_start(self.theme_toggle_btn, False, False, 0)
            rail.pack_end(foot, False, False, 0)

            root_hbox.pack_start(rail, False, False, 0)

            # ---- Main Workspace (KPI strip + stacked pages) -----------------
            main_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            main_vbox.get_style_context().add_class('cc-workspace')

            kpi_grid = Gtk.Grid()
            kpi_grid.get_style_context().add_class('cc-kpi-strip')
            kpi_grid.set_column_homogeneous(True)

            def add_kpi(col: int, title: str, separator: bool = True):
                cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                cell.get_style_context().add_class('cc-kpi-cell')
                if separator:
                    cell.get_style_context().add_class('cc-kpi-sep')
                cell.pack_start(self._make_label(title, css='cc-kpi-label', wrap=False), False, False, 0)
                val = self._make_label('—', css='cc-kpi-val', wrap=False)
                sub = self._make_label('', css='cc-kpi-sub', wrap=False)
                cell.pack_start(val, False, False, 0)
                cell.pack_start(sub, False, False, 0)
                kpi_grid.attach(cell, col, 0, 1, 1)
                return val, sub

            self.kpi_access_val, self.kpi_access_sub = add_kpi(0, 'SCREEN ACCESS')
            self.kpi_lease_val, self.kpi_lease_sub = add_kpi(1, 'CONTROL LEASE')
            self.kpi_policy_val, self.kpi_policy_sub = add_kpi(2, 'APP POLICY')
            self.kpi_safety_val, self.kpi_safety_sub = add_kpi(3, 'SAFETY & AT-SPI', separator=False)
            main_vbox.pack_start(kpi_grid, False, False, 0)

            self.stack = Gtk.Stack()
            self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self.stack.set_transition_duration(110)
            self.stack.add_titled(self._build_overview_page(), 'overview', 'Overview')
            self.stack.add_titled(self._build_apps_page(), 'apps', 'App Permissions')
            self.stack.add_titled(self._build_settings_page(), 'settings', 'Settings & MCP')
            self.stack.add_titled(self._build_logs_page(), 'logs', 'Activity & Logs')
            main_vbox.pack_start(self.stack, True, True, 0)

            root_hbox.pack_start(main_vbox, True, True, 0)
            self.add(root_hbox)
            self._select_page('overview')

        def _select_page(self, page_id: str):
            self._active_page = page_id
            self.stack.set_visible_child_name(page_id)
            for pid, btn in self._nav_buttons.items():
                ctx = btn.get_style_context()
                if pid == page_id:
                    ctx.add_class('cc-nav-active')
                else:
                    ctx.remove_class('cc-nav-active')
            if page_id == 'logs':
                self._refresh_audit_view()
                self._refresh_service_logs()

        def _scrolled_page(self) -> tuple[Gtk.ScrolledWindow, Gtk.Box]:
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            box.set_margin_top(20)
            box.set_margin_bottom(28)
            box.set_margin_start(24)
            box.set_margin_end(24)
            scroller.add(box)
            return scroller, box

        def _make_check_card(self, title: str, detail: str, buttons: list[Gtk.Widget]):
            card = self._make_card()
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            left.set_hexpand(True)
            title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            title_row.pack_start(self._make_label(title, css='cc-section', wrap=False), False, False, 0)
            badge = self._make_label('Checking…', css='cc-tag cc-tag-muted', wrap=False)
            title_row.pack_start(badge, False, False, 0)
            left.pack_start(title_row, False, False, 0)
            detail_lbl = self._make_label(detail, css='cc-muted')
            left.pack_start(detail_lbl, False, False, 0)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            btn_box.set_valign(Gtk.Align.CENTER)
            for btn in buttons:
                btn_box.pack_start(btn, False, False, 0)

            row.pack_start(left, True, True, 0)
            row.pack_end(btn_box, False, False, 0)
            card.pack_start(row, False, False, 0)
            return card, detail_lbl, badge

        # ---- Page 1: Overview -----------------------------------------------
        def _build_overview_page(self) -> Gtk.Widget:
            scroller, box = self._scrolled_page()

            self.hero_card = self._make_card('cc-card')
            hero_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            hero_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            hero_text.set_hexpand(True)
            self.hero_title = self._make_label('Checking ComputerCtrl…', css='cc-title')
            self.hero_detail = self._make_label('', css='cc-muted')
            hero_text.pack_start(self.hero_title, False, False, 0)
            hero_text.pack_start(self.hero_detail, False, False, 0)
            self.hero_tag = self._make_label('Checking', css='cc-tag cc-tag-muted', wrap=False)
            self.hero_tag.set_valign(Gtk.Align.START)
            hero_top.pack_start(hero_text, True, True, 0)
            hero_top.pack_end(self.hero_tag, False, False, 0)
            self.hero_card.pack_start(hero_top, False, False, 0)

            hero_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.start_btn = self._styled_button(
                'Start Screen Access', 'cc-btn-primary', lambda *_: self._on_start_or_resume()
            )
            self.stop_btn = self._styled_button(
                'Stop Access', 'cc-btn', lambda *_: self._run_action('stop')
            )
            self.kill_btn = self._styled_button(
                'Emergency Stop', 'cc-btn-danger-soft', lambda *_: self._on_emergency_stop()
            )
            hero_actions.pack_start(self.start_btn, False, False, 0)
            hero_actions.pack_start(self.stop_btn, False, False, 0)
            hero_actions.pack_end(self.kill_btn, False, False, 0)
            self.hero_card.pack_start(hero_actions, False, False, 2)
            box.pack_start(self.hero_card, False, False, 0)

            # Permission & Readiness Checklist Cards
            self.recover_btn = self._styled_button(
                'Recover Capture', 'cc-btn-soft', lambda *_: self._run_action('recover')
            )
            self.forget_btn = self._styled_button(
                'Forget Saved Grant', 'cc-btn', lambda *_: self._run_action('forget')
            )
            screen_card, self.screen_detail, self.screen_badge = self._make_check_card(
                'Screen & Remote Input Portal',
                'Lets ComputerCtrl capture screenshots and send authorized mouse/keyboard input.',
                [self.recover_btn, self.forget_btn],
            )
            box.pack_start(screen_card, False, False, 0)

            a11y_btn = self._styled_button(
                'Open Accessibility Settings', 'cc-btn', lambda *_: self._open_accessibility_settings()
            )
            a11y_card, self.a11y_detail, self.a11y_badge = self._make_check_card(
                'Desktop Accessibility (AT-SPI)',
                'Enables semantic element inspection, active-window verification, and per-app permissions.',
                [a11y_btn],
            )
            box.pack_start(a11y_card, False, False, 0)

            self.clear_kill_btn = self._styled_button(
                'Clear Emergency Stop', 'cc-btn-soft', lambda *_: self._run_action('clear_kill')
            )
            hotkey_card, self.hotkey_detail, self.hotkey_badge = self._make_check_card(
                'Emergency Stop Shortcut (Ctrl+Shift+Alt+C)',
                'Immediately blocks all agent input and revokes any active control lease.',
                [self.clear_kill_btn],
            )
            box.pack_start(hotkey_card, False, False, 0)

            self.release_btn = self._styled_button(
                'Release Control', 'cc-btn-danger-soft', lambda *_: self._run_action('release')
            )
            lease_card, self.lease_detail, self.lease_badge = self._make_check_card(
                'Agent Control Lease & Shared Monitor',
                'Only one agent may hold desktop control at a time.',
                [self.release_btn],
            )
            screen_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            screen_row.pack_start(self._make_label('Shared monitor:', css='cc-muted', wrap=False), False, False, 0)
            self.screen_combo = Gtk.ComboBoxText()
            self.screen_combo.connect('changed', self._on_screen_changed)
            screen_row.pack_start(self.screen_combo, True, True, 0)
            lease_card.pack_start(screen_row, False, False, 2)
            box.pack_start(lease_card, False, False, 0)

            return scroller

        # ---- Page 2: App Permissions ----------------------------------------
        def _build_apps_page(self) -> Gtk.Widget:
            scroller, box = self._scrolled_page()

            policy_card = self._make_card()
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            left.set_hexpand(True)
            left.pack_start(self._make_label('Allow control of any application', css='cc-section'), False, False, 0)
            left.pack_start(
                self._make_label(
                    'Turn this off to restrict agent input to your Approved Applications list below. '
                    'Protected apps (such as password managers) are always blocked.',
                    css='cc-muted',
                ),
                False,
                False,
                0,
            )
            self.allow_any_switch = Gtk.Switch()
            self.allow_any_switch.set_valign(Gtk.Align.CENTER)
            self.allow_any_switch.connect('notify::active', lambda *_: self._save_ui_settings())
            row.pack_start(left, True, True, 0)
            row.pack_end(self.allow_any_switch, False, False, 0)
            policy_card.pack_start(row, False, False, 0)
            box.pack_start(policy_card, False, False, 0)

            self.pending_card = self._make_card('cc-card-warn')
            self.pending_card.pack_start(
                self._make_label('Pending Application Requests', css='cc-section'), False, False, 0
            )
            self.pending_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.pending_card.pack_start(self.pending_box, False, False, 0)
            box.pack_start(self.pending_card, False, False, 0)

            approved_card = self._make_card()
            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hdr.pack_start(self._make_label('Approved Applications', css='cc-section'), True, True, 0)
            self.clear_approved_btn = self._styled_button('Clear All', 'cc-btn', self._on_clear_approved)
            hdr.pack_end(self.clear_approved_btn, False, False, 0)
            approved_card.pack_start(hdr, False, False, 0)

            add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.approved_entry = Gtk.Entry()
            self.approved_entry.get_style_context().add_class('cc-entry')
            self.approved_entry.set_placeholder_text('App name (e.g. firefox, code, libreoffice)')
            self.approved_entry.connect('activate', lambda *_: self._on_add_approved())
            add_btn = self._styled_button('Approve', 'cc-btn-primary', lambda *_: self._on_add_approved())
            add_row.pack_start(self.approved_entry, True, True, 0)
            add_row.pack_end(add_btn, False, False, 0)
            approved_card.pack_start(add_row, False, False, 0)

            running_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.running_combo = Gtk.ComboBoxText()
            self.running_combo.set_hexpand(True)
            refresh_running_btn = self._styled_button(
                'Scan Open Apps', 'cc-btn', lambda *_: self._scan_running_apps()
            )
            add_running_btn = self._styled_button(
                'Approve Selected', 'cc-btn-soft', lambda *_: self._on_approve_selected_running()
            )
            running_row.pack_start(self.running_combo, True, True, 0)
            running_row.pack_start(refresh_running_btn, False, False, 0)
            running_row.pack_start(add_running_btn, False, False, 0)
            approved_card.pack_start(running_row, False, False, 0)

            self.approved_list = Gtk.ListBox()
            self.approved_list.get_style_context().add_class('cc-list')
            self.approved_list.set_selection_mode(Gtk.SelectionMode.NONE)
            approved_card.pack_start(self.approved_list, False, False, 2)
            box.pack_start(approved_card, False, False, 0)

            blocked_card = self._make_card()
            blocked_card.pack_start(
                self._make_label('Protected Applications (Always Blocked)', css='cc-section'), False, False, 0
            )
            blocked_card.pack_start(
                self._make_label(
                    'Agent input is always refused when a matching application or window title is focused.',
                    css='cc-muted',
                ),
                False,
                False,
                0,
            )
            b_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.blocked_entry = Gtk.Entry()
            self.blocked_entry.get_style_context().add_class('cc-entry')
            self.blocked_entry.set_placeholder_text('Protected app or title substring (e.g. bitwarden)')
            self.blocked_entry.connect('activate', lambda *_: self._on_add_blocked())
            b_btn = self._styled_button('Block', 'cc-btn-danger-soft', lambda *_: self._on_add_blocked())
            b_row.pack_start(self.blocked_entry, True, True, 0)
            b_row.pack_end(b_btn, False, False, 0)
            blocked_card.pack_start(b_row, False, False, 0)

            self.blocked_list = Gtk.ListBox()
            self.blocked_list.get_style_context().add_class('cc-list')
            self.blocked_list.set_selection_mode(Gtk.SelectionMode.NONE)
            blocked_card.pack_start(self.blocked_list, False, False, 2)
            box.pack_start(blocked_card, False, False, 0)

            return scroller

        # ---- Page 3: Settings & MCP -----------------------------------------
        def _build_settings_page(self) -> Gtk.Widget:
            scroller, box = self._scrolled_page()

            def setting_row(title: str, detail: str, control: Gtk.Widget) -> Gtk.Box:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                left.set_hexpand(True)
                left.pack_start(self._make_label(title, css='cc-body'), False, False, 0)
                left.pack_start(self._make_label(detail, css='cc-muted'), False, False, 0)
                control.set_valign(Gtk.Align.CENTER)
                row.pack_start(left, True, True, 0)
                row.pack_end(control, False, False, 0)
                return row

            # Appearance card (Cupertino Light/Dark + 4 muted accents)
            appear_card = self._make_card()
            appear_card.pack_start(self._make_label('Appearance', css='cc-section'), False, False, 0)

            self.theme_combo = Gtk.ComboBoxText()
            self.theme_combo.append('light', 'Cupertino Light')
            self.theme_combo.append('dark', 'Cupertino Dark')
            self.theme_combo.connect('changed', lambda *_: self._on_appearance_changed())
            appear_card.pack_start(
                setting_row('Theme', 'Warm neutral light or muted dark surface.', self.theme_combo),
                False,
                False,
                0,
            )

            self.accent_combo = Gtk.ComboBoxText()
            self.accent_combo.append('tiffany', 'Muted Tiffany')
            self.accent_combo.append('periwinkle', 'Muted Periwinkle')
            self.accent_combo.append('sage', 'Muted Sage')
            self.accent_combo.append('ink', 'Monochrome Ink')
            self.accent_combo.connect('changed', lambda *_: self._on_appearance_changed())
            appear_card.pack_start(
                setting_row('Accent', 'Active highlight and primary action color.', self.accent_combo),
                False,
                False,
                0,
            )
            self.glow_combo = Gtk.ComboBoxText()
            self.glow_combo.append('active', 'Animated when agent is active')
            self.glow_combo.append('always', 'Always while screen access is on')
            self.glow_combo.append('static', 'Static (reduced motion)')
            self.glow_combo.append('off', 'Off')
            self.glow_combo.connect('changed', lambda *_: self._save_ui_settings())
            glow_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            glow_controls.pack_start(self.glow_combo, False, False, 0)
            preview_glow_btn = self._styled_button(
                'Preview', 'cc-btn-soft', lambda *_: self._preview_screen_glow()
            )
            glow_controls.pack_start(preview_glow_btn, False, False, 0)
            appear_card.pack_start(
                setting_row(
                    'Screen edge activity glow',
                    'Click-through spectrum border around the monitor while an agent controls the screen.',
                    glow_controls,
                ),
                False,
                False,
                0,
            )
            box.pack_start(appear_card, False, False, 0)

            # Startup & Daemon card
            startup_card = self._make_card()
            startup_card.pack_start(self._make_label('Startup & Daemon', css='cc-section'), False, False, 0)

            self.login_wayland_switch = Gtk.Switch()
            self.login_wayland_switch.connect(
                'notify::active', lambda sw, *_: self._on_service_login_toggled(WAYLAND_SERVICE, sw)
            )
            startup_card.pack_start(
                setting_row(
                    'Start screen access at login',
                    'Enables computerctrl-wayland.service automatically on login.',
                    self.login_wayland_switch,
                ),
                False,
                False,
                0,
            )

            self.login_tray_switch = Gtk.Switch()
            self.login_tray_switch.connect(
                'notify::active', lambda sw, *_: self._on_service_login_toggled(TRAY_SERVICE, sw)
            )
            startup_card.pack_start(
                setting_row(
                    'Start tray menu at login',
                    'Keeps the quick menu-bar indicator running in the background.',
                    self.login_tray_switch,
                ),
                False,
                False,
                0,
            )

            self.backend_combo = Gtk.ComboBoxText()
            self.backend_combo.append('auto', 'Auto (portal, wlroots fallback)')
            self.backend_combo.append('portal', 'Portal only (GNOME / KDE)')
            self.backend_combo.append('wlroots', 'wlroots virtual input (Sway / Hyprland)')
            self.backend_combo.connect('changed', lambda *_: self._save_ui_settings())
            startup_card.pack_start(
                setting_row(
                    'Wayland input backend',
                    'Applied the next time screen access starts.',
                    self.backend_combo,
                ),
                False,
                False,
                0,
            )

            self.hud_switch = Gtk.Switch()
            self.hud_switch.connect('notify::active', lambda *_: self._save_ui_settings())
            startup_card.pack_start(
                setting_row(
                    'On-screen HUD indicator',
                    'Shows a floating control banner while screen access is active (applies on restart).',
                    self.hud_switch,
                ),
                False,
                False,
                0,
            )
            box.pack_start(startup_card, False, False, 0)

            # Input & Auditing card
            input_card = self._make_card()
            input_card.pack_start(self._make_label('Input Behavior & Auditing', css='cc-section'), False, False, 0)

            self.style_combo = Gtk.ComboBoxText()
            self.style_combo.append('robot', 'Robot (pixel-exact, fast)')
            self.style_combo.append('human', 'Human (curved pointer, natural pacing)')
            self.style_combo.connect('changed', lambda *_: self._save_ui_settings())
            input_card.pack_start(
                setting_row(
                    'Input pacing style',
                    'Default pointer and typing style when COMPUTERCTRL_INPUT_STYLE is not set.',
                    self.style_combo,
                ),
                False,
                False,
                0,
            )

            adj = Gtk.Adjustment(value=60, lower=5, upper=300, step_increment=5, page_increment=30)
            self.ttl_spin = Gtk.SpinButton(adjustment=adj, climb_rate=5, digits=0)
            self.ttl_spin.connect('value-changed', lambda *_: self._save_ui_settings())
            input_card.pack_start(
                setting_row(
                    'Default control lease duration (seconds)',
                    'Maximum idle time before an agent lease expires automatically (5–300s).',
                    self.ttl_spin,
                ),
                False,
                False,
                0,
            )

            self.audit_switch = Gtk.Switch()
            self.audit_switch.connect('notify::active', lambda *_: self._save_ui_settings())
            input_card.pack_start(
                setting_row(
                    'Record local action audit log',
                    'Stores redacted timestamps and verbs privately (mode 0600); typed text is never saved.',
                    self.audit_switch,
                ),
                False,
                False,
                0,
            )
            box.pack_start(input_card, False, False, 0)

            # MCP Client Configuration card
            mcp_card = self._make_card()
            mcp_card.pack_start(self._make_label('MCP Client Configuration', css='cc-section'), False, False, 0)
            snippets = mcp_config_snippets()
            mcp_card.pack_start(
                self._make_label(
                    f'Connect Claude Desktop, Claude Code, or any stdio MCP client to: {snippets["command"]}',
                    css='cc-muted',
                ),
                False,
                False,
                0,
            )

            self.mcp_preview = Gtk.TextView()
            self.mcp_preview.get_style_context().add_class('cc-mono')
            self.mcp_preview.set_editable(False)
            self.mcp_preview.set_monospace(True)
            self.mcp_preview.get_buffer().set_text(snippets['json'])
            self.mcp_preview.set_left_margin(10)
            self.mcp_preview.set_right_margin(10)
            self.mcp_preview.set_top_margin(8)
            self.mcp_preview.set_bottom_margin(8)
            mcp_frame = Gtk.Box()
            mcp_frame.get_style_context().add_class('cc-code-frame')
            mcp_frame.pack_start(self.mcp_preview, True, True, 0)
            mcp_card.pack_start(mcp_frame, False, False, 2)

            copy_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, key, style in [
                ('Copy JSON (mcpServers)', 'json', 'cc-btn-primary'),
                ('Copy Claude Code CLI', 'claudeCli', 'cc-btn-soft'),
                ('Copy TOML', 'toml', 'cc-btn'),
            ]:
                btn = self._styled_button(
                    label, style, lambda _b, text=snippets[key]: self._copy_to_clipboard(text)
                )
                copy_row.pack_start(btn, False, False, 0)
            self.copy_feedback = self._make_label('', css='cc-tag cc-tag-ok', wrap=False)
            self.copy_feedback.set_no_show_all(True)
            copy_row.pack_end(self.copy_feedback, False, False, 0)
            mcp_card.pack_start(copy_row, False, False, 2)
            box.pack_start(mcp_card, False, False, 0)

            return scroller

        # ---- Page 4: Activity & Logs ----------------------------------------
        def _build_logs_page(self) -> Gtk.Widget:
            scroller, box = self._scrolled_page()

            audit_card = self._make_card()
            a_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            a_hdr.pack_start(
                self._make_label('Recent Agent Actions (Redacted Audit Log)', css='cc-section'), True, True, 0
            )
            refresh_audit = self._styled_button('Refresh', 'cc-btn', lambda *_: self._refresh_audit_view())
            clear_audit = self._styled_button('Clear', 'cc-btn-danger-soft', lambda *_: self._on_clear_audit())
            a_hdr.pack_end(clear_audit, False, False, 0)
            a_hdr.pack_end(refresh_audit, False, False, 0)
            audit_card.pack_start(a_hdr, False, False, 0)

            self.audit_view = Gtk.TextView()
            self.audit_view.get_style_context().add_class('cc-mono')
            self.audit_view.set_editable(False)
            self.audit_view.set_monospace(True)
            self.audit_view.set_left_margin(8)
            self.audit_view.set_top_margin(6)
            audit_scroll = Gtk.ScrolledWindow()
            audit_scroll.get_style_context().add_class('cc-code-frame')
            audit_scroll.set_min_content_height(200)
            audit_scroll.add(self.audit_view)
            audit_card.pack_start(audit_scroll, True, True, 0)
            box.pack_start(audit_card, False, False, 0)

            svc_card = self._make_card()
            s_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            s_hdr.pack_start(self._make_label('Wayland Daemon Service Logs', css='cc-section'), True, True, 0)
            refresh_svc = self._styled_button('Refresh', 'cc-btn', lambda *_: self._refresh_service_logs())
            s_hdr.pack_end(refresh_svc, False, False, 0)
            svc_card.pack_start(s_hdr, False, False, 0)

            self.svc_log_view = Gtk.TextView()
            self.svc_log_view.get_style_context().add_class('cc-mono')
            self.svc_log_view.set_editable(False)
            self.svc_log_view.set_monospace(True)
            self.svc_log_view.set_left_margin(8)
            self.svc_log_view.set_top_margin(6)
            svc_scroll = Gtk.ScrolledWindow()
            svc_scroll.get_style_context().add_class('cc-code-frame')
            svc_scroll.set_min_content_height(220)
            svc_scroll.add(self.svc_log_view)
            svc_card.pack_start(svc_scroll, True, True, 0)
            box.pack_start(svc_card, True, True, 0)

            return scroller

        # ---- State sync & interactions --------------------------------------
        def _load_settings_into_ui(self):
            cfg = settings_store.load_settings()
            self._syncing = True
            try:
                self.allow_any_switch.set_active(bool(cfg['allowAnyApplication']))
                self.backend_combo.set_active_id(cfg['waylandInputMode'])
                self.hud_switch.set_active(bool(cfg['hudEnabled']))
                self.style_combo.set_active_id(cfg['inputStyle'])
                self.ttl_spin.set_value(cfg['defaultLeaseTtl'])
                self.audit_switch.set_active(bool(cfg['auditLogEnabled']))
                self.theme_combo.set_active_id(cfg.get('uiTheme', 'light'))
                self.accent_combo.set_active_id(cfg.get('uiAccent', 'tiffany'))
                self.glow_combo.set_active_id(cfg.get('screenGlow', 'active'))
                self._update_theme_button_label(cfg.get('uiTheme', 'light'))
            finally:
                self._syncing = False
            self._rebuild_app_lists(cfg)
            self._refresh_audit_view()

        def _update_theme_button_label(self, theme: str):
            self.theme_toggle_btn.set_label(
                'Switch to Light Mode' if theme == 'dark' else 'Switch to Dark Mode'
            )

        def _on_appearance_changed(self):
            if self._syncing:
                return
            theme = self.theme_combo.get_active_id() or 'light'
            accent = self.accent_combo.get_active_id() or 'tiffany'
            settings_store.update_settings({'uiTheme': theme, 'uiAccent': accent})
            self._apply_theme(theme, accent)
            self._update_theme_button_label(theme)

        def _toggle_theme(self):
            cfg = settings_store.load_settings()
            next_theme = 'light' if cfg.get('uiTheme') == 'dark' else 'dark'
            accent = cfg.get('uiAccent', 'tiffany')
            settings_store.update_settings({'uiTheme': next_theme})
            self._syncing = True
            try:
                self.theme_combo.set_active_id(next_theme)
            finally:
                self._syncing = False
            self._apply_theme(next_theme, accent)
            self._update_theme_button_label(next_theme)

        def _save_ui_settings(self):
            if self._syncing:
                return
            patch = {
                'allowAnyApplication': self.allow_any_switch.get_active(),
                'waylandInputMode': self.backend_combo.get_active_id() or 'auto',
                'hudEnabled': self.hud_switch.get_active(),
                'screenGlow': self.glow_combo.get_active_id() or 'active',
                'inputStyle': self.style_combo.get_active_id() or 'robot',
                'defaultLeaseTtl': int(self.ttl_spin.get_value()),
                'auditLogEnabled': self.audit_switch.get_active(),
            }
            cfg = settings_store.update_settings(patch)
            self._update_policy_kpi(cfg)

        def _update_policy_kpi(self, cfg: dict):
            self.kpi_policy_val.set_text('Any App' if cfg['allowAnyApplication'] else 'Allowlist')
            self.kpi_policy_sub.set_text(
                f'{len(cfg["approvedApplications"])} approved · {len(cfg["blockedApplications"])} protected'
            )

        def _rebuild_app_lists(self, cfg: dict):
            self._update_policy_kpi(cfg)
            for child in self.pending_box.get_children():
                self.pending_box.remove(child)
            pending = settings_store.list_pending_approvals()
            apps_badge = self._nav_badges['apps']
            if pending:
                apps_badge.set_text(str(len(pending)))
                apps_badge.get_style_context().add_class('cc-nav-badge-warn')
                apps_badge.show()
                self.pending_card.show()
                for entry in pending:
                    app_name = entry['app']
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    desc = app_name
                    if entry.get('window') and entry['window'] != app_name:
                        desc += f' — {entry["window"]}'
                    row.pack_start(self._make_label(desc, css='cc-body'), True, True, 0)
                    allow_btn = self._styled_button(
                        'Always Allow', 'cc-btn-primary', lambda _b, name=app_name: self._approve_app(name)
                    )
                    block_btn = self._styled_button(
                        'Block', 'cc-btn-danger-soft', lambda _b, name=app_name: self._block_app(name)
                    )
                    dismiss_btn = self._styled_button(
                        'Dismiss', 'cc-btn', lambda _b, name=app_name: self._dismiss_pending(name)
                    )
                    row.pack_end(dismiss_btn, False, False, 0)
                    row.pack_end(block_btn, False, False, 0)
                    row.pack_end(allow_btn, False, False, 0)
                    self.pending_box.pack_start(row, False, False, 0)
                self.pending_box.show_all()
            else:
                apps_badge.get_style_context().remove_class('cc-nav-badge-warn')
                approved_n = len(cfg.get('approvedApplications') or [])
                if approved_n:
                    apps_badge.set_text(str(approved_n))
                    apps_badge.show()
                else:
                    apps_badge.hide()
                self.pending_card.hide()

            for child in self.approved_list.get_children():
                self.approved_list.remove(child)
            approved = cfg.get('approvedApplications') or []
            self.clear_approved_btn.set_sensitive(bool(approved))
            if not approved:
                empty = Gtk.ListBoxRow()
                empty.add(self._make_label('No specifically approved apps yet.', css='cc-muted'))
                self.approved_list.add(empty)
            else:
                for app_name in approved:
                    lb_row = Gtk.ListBoxRow()
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    row.get_style_context().add_class('cc-list-row')
                    row.pack_start(self._make_label(app_name, css='cc-body', wrap=False), True, True, 0)
                    rm_btn = self._styled_button(
                        'Remove', 'cc-btn', lambda _b, name=app_name: self._revoke_app(name)
                    )
                    row.pack_end(rm_btn, False, False, 0)
                    lb_row.add(row)
                    self.approved_list.add(lb_row)
            self.approved_list.show_all()

            for child in self.blocked_list.get_children():
                self.blocked_list.remove(child)
            blocked = cfg.get('blockedApplications') or []
            if not blocked:
                empty = Gtk.ListBoxRow()
                empty.add(self._make_label('No protected apps configured.', css='cc-muted'))
                self.blocked_list.add(empty)
            else:
                for app_name in blocked:
                    lb_row = Gtk.ListBoxRow()
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    row.get_style_context().add_class('cc-list-row')
                    row.pack_start(self._make_label(app_name, css='cc-body', wrap=False), True, True, 0)
                    rm_btn = self._styled_button(
                        'Remove', 'cc-btn', lambda _b, name=app_name: self._unblock_app(name)
                    )
                    row.pack_end(rm_btn, False, False, 0)
                    lb_row.add(row)
                    self.blocked_list.add(lb_row)
            self.blocked_list.show_all()

        def _approve_app(self, name: str):
            self._rebuild_app_lists(settings_store.approve_application(name))

        def _revoke_app(self, name: str):
            self._rebuild_app_lists(settings_store.revoke_application(name))

        def _block_app(self, name: str):
            self._rebuild_app_lists(settings_store.block_application(name))

        def _unblock_app(self, name: str):
            self._rebuild_app_lists(settings_store.unblock_application(name))

        def _dismiss_pending(self, name: str):
            settings_store.dismiss_pending_approval(name)
            self._rebuild_app_lists(settings_store.load_settings())

        def _on_add_approved(self):
            name = self.approved_entry.get_text().strip()
            if not name:
                return
            self.approved_entry.set_text('')
            self._approve_app(name)

        def _on_add_blocked(self):
            name = self.blocked_entry.get_text().strip()
            if not name:
                return
            self.blocked_entry.set_text('')
            self._block_app(name)

        def _on_clear_approved(self, *_):
            self._rebuild_app_lists(settings_store.clear_approved_applications())

        def _scan_running_apps(self):
            def work():
                apps = detect_running_apps()
                GLib.idle_add(self._populate_running_apps, apps)
            threading.Thread(target=work, daemon=True).start()

        def _populate_running_apps(self, apps: list[str]):
            self.running_combo.remove_all()
            if not apps:
                self.running_combo.append_text('No desktop apps detected via AT-SPI')
                self.running_combo.set_active(0)
                return False
            for app_name in apps:
                self.running_combo.append_text(app_name)
            self.running_combo.set_active(0)
            return False

        def _on_approve_selected_running(self):
            selected = self.running_combo.get_active_text()
            if not selected or selected.startswith('No desktop apps'):
                return
            self._approve_app(selected)

        def _copy_to_clipboard(self, text: str):
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(text, -1)
            clipboard.store()
            self.copy_feedback.set_text('Copied')
            self.copy_feedback.show()
            GLib.timeout_add_seconds(2, lambda: (self.copy_feedback.hide(), False)[1])

        def _preview_screen_glow(self):
            exe = shutil.which('computerctrl-glow')
            if exe:
                cmd = [exe, 'preview', '4']
            else:
                candidate = Path(__file__).resolve().parents[2] / 'bin' / 'computerctrl-glow'
                cmd = (
                    [str(candidate), 'preview', '4']
                    if candidate.exists()
                    else [sys.executable, str(Path(__file__).resolve().with_name('screen_glow.py')), 'preview', '4']
                )
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass

        def _open_accessibility_settings(self):
            def work():
                for cmd in (
                    ['gnome-control-center', 'universal-access'],
                    ['systemsettings', 'kcm_access'],
                    ['xdg-open', 'settings://universal-access'],
                ):
                    if shutil.which(cmd[0]):
                        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        return
            threading.Thread(target=work, daemon=True).start()

        def _on_start_or_resume(self):
            if self._killed and not self._needs_restart:
                self._run_action('clear_kill')
            elif self._killed or self._needs_restart:
                self._run_action('restart')
            else:
                self._run_action('start')

        def _on_emergency_stop(self):
            self._run_action('kill')

        def _on_screen_changed(self, combo):
            if self._syncing:
                return
            idx = combo.get_active()
            if 0 <= idx < len(self._screen_indices):
                self._run_action('screen', self._screen_indices[idx])

        def _on_service_login_toggled(self, unit: str, switch: Gtk.Switch):
            if self._syncing:
                return
            verb = 'enable' if switch.get_active() else 'disable'
            self._run_action('service_toggle', (unit, verb))

        def _run_action(self, verb: str, payload=None):
            if self._busy:
                return
            self._busy = True
            self.header.set_subtitle('Updating…')

            def work():
                error = None
                try:
                    _, _, token_file = _control_paths()
                    if verb == 'release':
                        from control_client import cancel
                        if self._owner_lease_id:
                            cancel(self._owner_lease_id)
                    elif verb == 'kill':
                        try:
                            send_daemon_command(['kill', 'control-center'])
                        except (OSError, RuntimeError):
                            from hud_overlay import trigger_kill
                            trigger_kill('control-center', notify=False)
                    elif verb == 'clear_kill':
                        try:
                            send_daemon_command(['clear_kill'])
                        except (OSError, RuntimeError):
                            from wayland_input import _kill_file_path
                            Path(_kill_file_path()).unlink(missing_ok=True)
                    elif verb in ('screen', 'recover'):
                        cli = shutil.which('computerctrl') or str(Path(__file__).resolve().parents[2] / 'bin' / 'computerctrl')
                        cmd = [cli, 'select-screen', str(payload)] if verb == 'screen' else [cli, 'recover-capture']
                        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=20)
                    elif verb == 'service_toggle':
                        unit, op = payload
                        res = _run_systemctl(op, unit, timeout=10)
                        if res.returncode != 0:
                            raise RuntimeError(res.stderr.strip() or f'systemctl {op} {unit} failed')
                    elif verb in ('start', 'stop', 'restart', 'forget'):
                        op = 'stop' if verb == 'forget' else verb
                        res = _run_systemctl(op, WAYLAND_SERVICE, timeout=20)
                        if res.returncode != 0:
                            raise RuntimeError(res.stderr.strip() or f'systemctl {op} {WAYLAND_SERVICE} failed')
                        if verb == 'forget':
                            Path(token_file).unlink(missing_ok=True)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    error = str(exc)
                GLib.idle_add(done, error)

            def done(error):
                self._busy = False
                if error:
                    dialog = Gtk.MessageDialog(
                        transient_for=self,
                        modal=True,
                        text='ComputerCtrl',
                        secondary_text=error,
                        buttons=Gtk.ButtonsType.CLOSE,
                    )
                    dialog.connect('response', lambda w, *_: w.destroy())
                    dialog.show_all()
                self.refresh(force_logs=True)
                return False

            threading.Thread(target=work, daemon=True).start()

        def _refresh_audit_view(self):
            entries = settings_store.read_audit(limit=80)
            logs_badge = self._nav_badges['logs']
            if entries:
                logs_badge.set_text(str(len(entries)))
                logs_badge.show()
            else:
                logs_badge.hide()
            if not entries:
                self.audit_view.get_buffer().set_text('No agent actions recorded yet.')
                return
            lines = []
            for item in entries:
                ts = _format_timestamp(item.get('ts'))
                ok = 'OK' if item.get('ok', True) else 'ERR'
                app_txt = f' [{item["app"]}]' if item.get('app') else ''
                summary = f' {item["summary"]}' if item.get('summary') else ''
                err = f' — {item["error"]}' if item.get('error') else ''
                lines.append(f'{ts}  {ok:<3}  {item.get("verb", ""):<14}{app_txt}{summary}{err}')
            self.audit_view.get_buffer().set_text('\n'.join(lines))

        def _on_clear_audit(self):
            settings_store.clear_audit()
            self._refresh_audit_view()

        def _refresh_service_logs(self):
            def work():
                try:
                    res = subprocess.run(
                        ['journalctl', '--user', '-u', WAYLAND_SERVICE, '-n', '50', '--no-pager', '-o', 'short-iso'],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    text = res.stdout or res.stderr or 'No logs available.'
                except (OSError, subprocess.SubprocessError) as exc:
                    text = f'Could not read journalctl logs: {exc}'
                GLib.idle_add(lambda: (self.svc_log_view.get_buffer().set_text(text), False)[1])

            threading.Thread(target=work, daemon=True).start()

        def refresh(self, force_logs: bool = False):
            if self._polling or self._busy:
                return True
            self._polling = True

            def work():
                status = probe_daemon()
                wl_active, wl_enabled = _service_state(WAYLAND_SERVICE)
                _, tray_enabled = _service_state(TRAY_SERVICE)
                try:
                    from accessibility_health import status as a11y_status
                    a11y = status.get('accessibility') or a11y_status()
                except (ImportError, OSError, RuntimeError):
                    a11y = {'available': False}
                _, _, token_file = _control_paths()
                saved_grant = Path(token_file).exists()
                cfg = settings_store.load_settings()
                GLib.idle_add(apply_update, status, wl_active, wl_enabled, tray_enabled, a11y, saved_grant, cfg)

            def apply_update(status, wl_active, wl_enabled, tray_enabled, a11y, saved_grant, cfg):
                self._polling = False
                self._killed = bool(status.get('killed'))
                self._needs_restart = bool(status.get('sessionRestartRequired'))
                ready = bool(status.get('inputAuthorised'))

                headline, detail, severity = format_status_summary(status, wl_active)
                self.header.set_subtitle(headline)
                self.hero_title.set_text(headline)
                self.hero_detail.set_text(detail)

                hero_ctx = self.hero_card.get_style_context()
                for cls in ('cc-card', 'cc-card-soft', 'cc-card-warn', 'cc-card-danger'):
                    hero_ctx.remove_class(cls)
                if severity == 'error':
                    hero_ctx.add_class('cc-card-danger')
                    self._set_tag(self.hero_tag, 'Emergency Stop', 'danger')
                    self._set_tag(self.rail_status_pill, '⛔ Emergency Stop', 'danger')
                elif severity == 'warning':
                    hero_ctx.add_class('cc-card-warn')
                    self._set_tag(self.hero_tag, 'Action Needed', 'warn')
                    self._set_tag(self.rail_status_pill, '● Waiting', 'warn')
                elif severity in ('ok', 'active'):
                    hero_ctx.add_class('cc-card-soft')
                    self._set_tag(self.hero_tag, 'Active' if severity == 'active' else 'Ready', 'ok')
                    self._set_tag(self.rail_status_pill, '● Ready', 'ok')
                else:
                    hero_ctx.add_class('cc-card')
                    self._set_tag(self.hero_tag, 'Stopped', 'muted')
                    self._set_tag(self.rail_status_pill, '○ Stopped', 'muted')

                self.start_btn.set_label(
                    'Resume Screen Access' if (self._killed or self._needs_restart) else 'Start Screen Access'
                )
                self.start_btn.set_sensitive(
                    self._killed or self._needs_restart or wl_active not in ('active', 'activating')
                )
                self.stop_btn.set_sensitive(wl_active in ('active', 'activating') or bool(status.get('daemonAlive')))
                self.kill_btn.set_sensitive(not self._killed)
                self.rail_kill_btn.set_sensitive(not self._killed)

                # KPI 1: Screen Access
                backend_note = status.get('inputBackend') or cfg.get('waylandInputMode', 'auto')
                self.kpi_access_val.set_text(
                    'Active' if ready else ('Waiting' if wl_active in ('active', 'activating') else 'Stopped')
                )
                self.kpi_access_sub.set_text(
                    f'{backend_note} · {"grant saved" if saved_grant else "no saved grant"}'
                )

                # Card 1: Screen & input
                if ready:
                    self._set_tag(self.screen_badge, 'Active', 'ok')
                elif wl_active in ('active', 'activating'):
                    self._set_tag(self.screen_badge, 'Waiting', 'warn')
                else:
                    self._set_tag(self.screen_badge, 'Stopped', 'muted')
                grant_note = 'Remembered portal grant saved.' if saved_grant else 'No saved portal grant yet.'
                self.screen_detail.set_text(f'Backend: {backend_note}. {grant_note}')
                self.forget_btn.set_sensitive(saved_grant)

                owner = (status.get('control') or {}).get('owner')
                self._owner_lease_id = owner['leaseId'] if owner else None
                self.recover_btn.set_sensitive(ready and not owner and not self._needs_restart)

                # KPI 2 & Card 4: Lease
                if owner:
                    rem = max(0, int(owner.get('expiresInMs', 0)) // 1000)
                    self.kpi_lease_val.set_text(f'Held ({rem}s)')
                    self.kpi_lease_sub.set_text(owner.get('label', 'Agent'))
                    self._set_tag(self.lease_badge, f'Held · {rem}s', 'warn')
                    self.lease_detail.set_text(f'Held by: {owner.get("label")} (session {owner.get("session")}).')
                else:
                    self.kpi_lease_val.set_text('Available')
                    self.kpi_lease_sub.set_text('No active agent lease')
                    self._set_tag(self.lease_badge, 'Available', 'ok')
                    self.lease_detail.set_text('No agent currently holds desktop control.')
                self.release_btn.set_sensitive(bool(owner))

                # Card 2: Accessibility
                if a11y.get('available'):
                    enabled_flag = a11y.get('enabled')
                    self._set_tag(self.a11y_badge, 'Enabled' if enabled_flag else 'Bus Ready', 'ok' if enabled_flag else 'info')
                    self.a11y_detail.set_text(
                        'AT-SPI accessibility bus is active and enabled for desktop inspection.'
                        if enabled_flag
                        else 'AT-SPI bus is reachable; enable toolkit accessibility in desktop settings for richer controls.'
                    )
                else:
                    self._set_tag(self.a11y_badge, 'Unavailable', 'warn')
                    self.a11y_detail.set_text(
                        a11y.get('recovery') or 'Enable desktop accessibility so ComputerCtrl can inspect UI controls and active apps.'
                    )

                # KPI 4 & Card 3: Safety & Hotkey
                hk = status.get('killHotkey') or {}
                a11y_short = 'AT-SPI on' if a11y.get('available') else 'AT-SPI off'
                if self._killed:
                    self.kpi_safety_val.set_text('Stopped')
                    self.kpi_safety_sub.set_text(f'Emergency latch · {a11y_short}')
                    self._set_tag(self.hotkey_badge, 'Latched', 'danger')
                elif hk.get('nativeWayland') == 'bound' or hk.get('backends'):
                    self.kpi_safety_val.set_text('Armed')
                    self.kpi_safety_sub.set_text(f'Ctrl+Shift+Alt+C · {a11y_short}')
                    self._set_tag(self.hotkey_badge, 'Armed', 'ok')
                else:
                    self.kpi_safety_val.set_text('Ready')
                    self.kpi_safety_sub.set_text(f'App/Tray stop · {a11y_short}')
                    self._set_tag(self.hotkey_badge, 'Ready', 'info')
                self.clear_kill_btn.set_sensitive(self._killed)
                backends = ', '.join(hk.get('backends') or []) or 'tray / control center'
                self.hotkey_detail.set_text(f'Active stop listeners: {backends}.')

                screens = (status.get('sharedScreens') or {}).get('screens') or []
                signature = tuple((s['index'], s['name'], s['selected']) for s in screens)
                if signature != self._screen_signature:
                    self._screen_signature = signature
                    self._screen_indices = [s['index'] for s in screens]
                    self._syncing = True
                    try:
                        self.screen_combo.remove_all()
                        active_pos = 0
                        for pos, scr in enumerate(screens):
                            self.screen_combo.append_text(scr['name'])
                            if scr.get('selected'):
                                active_pos = pos
                        if screens:
                            self.screen_combo.set_active(active_pos)
                            self.screen_combo.set_sensitive(len(screens) > 1)
                        else:
                            self.screen_combo.append_text('No shared screens active')
                            self.screen_combo.set_active(0)
                            self.screen_combo.set_sensitive(False)
                    finally:
                        self._syncing = False

                self._syncing = True
                try:
                    self.login_wayland_switch.set_active(wl_enabled)
                    self.login_tray_switch.set_active(tray_enabled)
                    self.allow_any_switch.set_active(bool(cfg['allowAnyApplication']))
                finally:
                    self._syncing = False

                self._rebuild_app_lists(cfg)
                if force_logs or self._active_page == 'logs':
                    self._refresh_audit_view()
                    self._refresh_service_logs()
                return False

            threading.Thread(target=work, daemon=True).start()
            return True

    class ControlCenterApp(Gtk.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
            self.window = None

        def do_activate(self):
            if self.window is None:
                self.window = ControlCenterWindow(self)
                self.window.show_all()
                self.window._load_settings_into_ui()
                self.window._scan_running_apps()
                self.window._refresh_service_logs()
            self.window.present()

    return ControlCenterApp()


def main(argv=None) -> int:
    app = build_application()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == '__main__':
    raise SystemExit(main())
