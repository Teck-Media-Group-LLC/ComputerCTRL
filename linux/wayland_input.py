#!/usr/bin/env python3
"""Wayland input via the XDG RemoteDesktop portal — the real-desktop actuator
for GNOME/Fedora (the sanctioned path: /dev/uinput is root-only, xdotool is
X11-only). Mirrors portal_shot.py's async D-Bus Request/Response pattern.

Absolute pointer motion requires a PipeWire stream, so we bind RemoteDesktop to
a ScreenCast stream and address motion by that stream node. The consent dialog
appears once per session; to keep the grant alive across many calls, run this as
a persistent daemon (`wayland_input.py daemon`) that reads verbs on stdin —
one-shot invocations each re-prompt.

Validated on real GNOME/Fedora. Keyboard uses layout-independent XKB keysyms
(NotifyKeyboardKeysym) with evdev keycodes as fallback. Verbs mirror the
computerctrl backend: move/moverel/click/drag/type/key/scroll/status/cursorpos.
"""
import hmac
import sys, os
from gi.repository import Gio, GLib
if __name__ == '__main__':
    sys.modules.setdefault('wayland_input', sys.modules[__name__])

PORTAL = 'org.freedesktop.portal.Desktop'
PATH = '/org/freedesktop/portal/desktop'
# Import must stay usable for pure/offline helpers (including hardening tests)
# when a sandbox cannot expose a session bus. Live portal operations fail with a
# clear error at use time rather than making every module import fail.
BUS = None
BUS_ERROR = None
try:
    BUS = Gio.bus_get_sync(Gio.BusType.SESSION, None)
except GLib.GError as e:
    BUS_ERROR = str(e)

# keysym-ish name -> evdev keycode for common keys (extend as needed). Absolute
# keycodes are Linux input-event codes (see linux/input-event-codes.h).
KEYCODES = {
    # Linux evdev keycodes (KEY_*). NOTE: Escape is 1, not 9 (9 is KEY_8) — an
    # earlier off-by-that bug made every "Escape" type an 8.
    'Return': 28, 'Enter': 28, 'Tab': 15, 'Escape': 1, 'space': 57, ' ': 57, 'BackSpace': 14,
    'Delete': 111, 'Up': 103, 'Down': 108, 'Left': 105, 'Right': 106, 'Home': 102,
    'End': 107, 'PageUp': 104, 'PageDown': 109, 'ctrl': 29, 'shift': 42, 'alt': 56, 'super': 125,
    # punctuation (unshifted) so URLs/emails type correctly, not just letters
    '.': 52, ',': 51, '/': 53, '-': 12, '=': 13, ';': 39, "'": 40, '`': 41,
    '[': 26, ']': 27, '\\': 43,
}
# characters that are the SHIFTED form of a base key (US layout)
SHIFTMAP = {
    '!': '1', '@': '2', '#': '3', '$': '4', '%': '5', '^': '6', '&': '7',
    '*': '8', '(': '9', ')': '0', '_': '-', '+': '=', ':': ';', '"': "'",
    '<': ',', '>': '.', '?': '/', '{': '[', '}': ']', '|': '\\', '~': '`',
}
for i, ch in enumerate('1234567890'):
    KEYCODES[ch] = 2 + i
ROWS = ['qwertyuiop', 'asdfghjkl', 'zxcvbnm']
BASES = [16, 30, 44]
for row, base in zip(ROWS, BASES, strict=True):
    for i, ch in enumerate(row):
        KEYCODES[ch] = base + i
BTN = {'left': 0x110, 'middle': 0x112, 'right': 0x111}   # BTN_LEFT/RIGHT/MIDDLE

# XKB keysyms — layout-INDEPENDENT symbol codes (the robust keyboard path).
# Printable-ASCII & Latin-1 keysyms equal the codepoint; other unicode is
# 0x01000000+codepoint; named keys use standard XKB values. The compositor maps
# each to the right keycode+modifiers on the CURRENT layout, so this survives
# keyboard/layout changes (physical or virtual) — unlike raw evdev keycodes.
KEYSYMS = {
    'Return': 0xff0d, 'Enter': 0xff0d, 'KP_Enter': 0xff8d,
    'Tab': 0xff09, 'Escape': 0xff1b, 'esc': 0xff1b,
    'BackSpace': 0xff08, 'backspace': 0xff08,
    'Delete': 0xffff, 'del': 0xffff, 'space': 0x20, ' ': 0x20,
    'Up': 0xff52, 'Down': 0xff54, 'Left': 0xff51, 'Right': 0xff53,
    'Home': 0xff50, 'End': 0xff57,
    'PageUp': 0xff55, 'Prior': 0xff55, 'PageDown': 0xff56, 'Next': 0xff56,
    'Insert': 0xff63, 'Caps_Lock': 0xffe5,
    'ctrl': 0xffe3, 'control': 0xffe3, 'Control_L': 0xffe3, 'Control_R': 0xffe4,
    'shift': 0xffe1, 'Shift_L': 0xffe1, 'Shift_R': 0xffe2,
    'alt': 0xffe9, 'Alt_L': 0xffe9, 'Alt_R': 0xffea,
    'super': 0xffeb, 'Super_L': 0xffeb, 'Super_R': 0xffec,
    'meta': 0xffeb, 'Meta_L': 0xffe7, 'Meta_R': 0xffe8,
}
for _i in range(1, 13):
    KEYSYMS[f'F{_i}'] = 0xffbe + (_i - 1)   # F1..F12
_KEYSYMS_LOWER = {k.lower(): v for k, v in KEYSYMS.items()}

def char_to_keysym(c):
    if c in ('\n', '\r'): return KEYSYMS['Return']
    if c == '\t': return KEYSYMS['Tab']
    o = ord(c)
    return o if o < 0x100 else 0x01000000 + o

def named_keysym(name):
    if name in KEYSYMS:
        return KEYSYMS[name]
    if len(name) == 1:
        return char_to_keysym(name)
    return _KEYSYMS_LOWER.get(name.lower())

# Request a revocable standing grant when supported by the portal backend.
# Store each rotated restore token privately; a backend may still prompt when
# permissions are revoked or the saved monitor selection is no longer valid.
# State lives under XDG_STATE_HOME (or COMPUTERCTRL_STATE_DIR); the control
# socket under XDG_RUNTIME_DIR (falls back to state). Never under world-readable /tmp.
def state_dir():
    override = os.environ.get('COMPUTERCTRL_STATE_DIR')
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return os.path.join(xdg, 'computerctrl')
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')

def runtime_dir():
    if os.environ.get('COMPUTERCTRL_STATE_DIR'):
        return state_dir()
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR')
    if xdg_rt:
        return os.path.join(xdg_rt, 'computerctrl')
    return state_dir()

def ensure_dir(path, mode=0o700):
    os.makedirs(path, mode=mode, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path

def secure_write(path, data, mode=0o600):
    parent = os.path.dirname(path)
    if parent:
        ensure_dir(parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        payload = data if isinstance(data, bytes) else str(data).encode('utf-8')
        os.write(fd, payload)
    finally:
        os.close(fd)

STATE_DIR = state_dir()
TOKEN_FILE = os.path.join(STATE_DIR, 'restore_token')

def _load_token():
    try:
        with open(TOKEN_FILE) as saved:
            return saved.read().strip() or None
    except Exception:
        return None

def _save_token(tok):
    if not tok:
        return
    try:
        secure_write(TOKEN_FILE, tok)
    except Exception:
        pass

def _remember_usable_grant(res):
    """Do not keep restoring a grant whose selected display disappeared."""
    if res.get('streams') and int(res.get('devices', 0)) & 1:
        _save_token(res.get('restore_token'))
    else:
        try:
            os.replace(TOKEN_FILE, TOKEN_FILE + '.unusable')
        except FileNotFoundError:
            pass


def _portal_token(prefix='wc'):
    """Unique portal handle_token (portal-legal: [A-Za-z0-9_])."""
    import binascii
    return f'{prefix}_{binascii.hexlify(os.urandom(8)).decode()}'

class PortalUnavailable(RuntimeError):
    """RemoteDesktop is absent/explicitly unsupported, never consent denial."""


def start_remote(override=None, portal_probe=None, portal_factory=None, client_factory=None, wlroots_factory=None, allow_wlroots=True):
    """Select and start once; only explicit unsupported RD errors permit auto fallback.

    Injectable factories let offline tests cover failures without a host session.
    """
    from wlroots_protocol import select_backend, unsupported_portal_error
    override = override or os.environ.get('COMPUTERCTRL_WAYLAND_INPUT', 'auto')
    if override not in ('auto', 'portal', 'wlroots'):
        raise ValueError('COMPUTERCTRL_WAYLAND_INPUT must be portal, wlroots or auto')
    portal_factory = portal_factory or Remote
    if portal_probe is None:
        def portal_probe():
            if BUS is None:
                raise RuntimeError(f'Wayland session D-Bus is unavailable: {BUS_ERROR}')
            try:
                result = BUS.call_sync(PORTAL, PATH, 'org.freedesktop.DBus.Properties', 'GetAll',
                    GLib.Variant('(s)', ('org.freedesktop.portal.RemoteDesktop',)),
                    None, Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
                # GetAll may return an empty map for an absent interface.
                return bool(result) and bool(result.get('AvailableDeviceTypes', 0) & 3)
            except GLib.GError as exc:
                if unsupported_portal_error(exc): return False
                raise
    available = override == 'portal' or (override == 'auto' and portal_probe())
    if available:
        remote = portal_factory()
        try:
            remote.start()
            return remote
        except PortalUnavailable:
            if override == 'portal': raise
    if not allow_wlroots:
        raise RuntimeError('wlroots input requires the guarded daemon (session lock, HUD and kill listener). Start computerctrl-wayland daemon first.')
    if client_factory is None or wlroots_factory is None:
        from wlroots_input import WaylandClient, WlrootsRemote
        client_factory = client_factory or WaylandClient
        wlroots_factory = wlroots_factory or WlrootsRemote
    client = client_factory()
    try:
        select_backend(override, False, client.globals)
        remote = wlroots_factory(client)
    except Exception:
        client.close()
        raise
    remote.start()
    return remote


class Remote:
    input_backend = 'portal'
    capture_backend = 'screencast'
    def __init__(self):
        from control_lease import ControlLease
        def cancelled(lease_id):
            path = os.path.join(runtime_dir(), 'control-cancel', lease_id)
            if not os.path.exists(path):
                return False
            try: os.unlink(path)
            except OSError: pass
            return True
        self.control = ControlLease(cancelled=cancelled)
        self.control_context = None
        self.capture_recovery_required = False
        self.display_session_restart_required = False
        self.capture_change_reason = None
        self.capture_dimensions = None
        self.recovery_watchers = {}
        self.session = None
        self.devices = 0
        self.started = False
        self.stream = None           # (node_id, {props})
        self.streams = []
        self.selected_stream = 0
        self.capture_id = _portal_token('capture')
        self.stream_size = None      # (w, h) from portal Start streams props
        self.stream_position = None  # (x, y) desktop origin of shared monitor
        self.loop = GLib.MainLoop()
        self.last_pos = (0, 0)       # last commanded pointer position (cursor feedback)
        self.last_pos_at = None
        self.last_pos_scope = None
        self.alive = True            # cleared when the compositor revokes the session
        self._keysym_ok = None       # None=untried, True=works, False=fall back to keycodes
        self.frames = None           # StreamFrameBuffer | None (live PipeWire eye)
        self.killed = False          # emergency stop latch

    def _call(self, iface, method, params):
        if BUS is None:
            raise RuntimeError(f'Wayland session D-Bus is unavailable: {BUS_ERROR or "unknown error"}')
        if method.startswith('Notify'):
            releasing = method in ('NotifyKeyboardKeysym', 'NotifyKeyboardKeycode', 'NotifyPointerButton') and params.unpack()[-1] == 0
            if not releasing:
                ctx = GLib.MainContext.default()
                while ctx.pending():
                    ctx.iteration(False)
                if self.killed or kill_latched():
                    self.killed = True
                    self.control.revoke('emergency-stop')
                    raise RuntimeError('ComputerCTRL emergency stop is active')
                if not self.alive or not self.started:
                    raise RuntimeError('Screen access has ended; start it again from the tray')
                self.require_control()
        try:
            return BUS.call_sync(PORTAL, PATH, iface, method, params,
                                 None, Gio.DBusCallFlags.NONE, 5000, None)
        except GLib.GError as e:
            # A revoked/closed session (user hit "stop sharing", logout, etc.)
            # fails every Notify*. Mark dead so `status` reports it and the agent
            # knows to re-consent instead of silently no-op'ing.
            msg = str(e).lower()
            if 'not allowed' in msg or 'closed' in msg or 'no such' in msg:
                self.alive = False
            raise

    def _request(self, iface, method, args_builder, token=None, timeout_s=180):
        """Portal Request/Response: subscribe, invoke, wait for Response.

        Multi-monitor / GNOME sometimes delivers Response on a path that does
        not exactly match our prediction, or fires before MainLoop.run(). We:
          - match by handle_token suffix (not only exact path)
          - subscribe with path=None (all Request.Response)
          - drain the default MainContext after call_sync before blocking
        """
        token = token or _portal_token('req')
        sender = BUS.get_unique_name().lstrip(':').replace('.', '_')
        req_path = f'{PATH}/request/{sender}/{token}'
        result = {}
        timer = None

        def on_resp(connection, sender_name, object_path, interface_name, signal_name, params):
            # Exact path, or any request whose last component is our handle_token.
            if object_path != req_path and not str(object_path).endswith('/' + token):
                return
            code, res = params.unpack()
            result['code'] = code
            result['res'] = res
            result['path'] = object_path
            self.loop.quit()

        # path=None: catch Response even if sender token mangling differs slightly.
        sub = BUS.signal_subscribe(
            PORTAL, 'org.freedesktop.portal.Request', 'Response',
            None, None, Gio.DBusSignalFlags.NONE, on_resp)
        try:
            self._call(iface, method, args_builder(token))
            # If Response already queued (instant restore / race), consume it.
            ctx = GLib.MainContext.default()
            while ctx.pending():
                ctx.iteration(False)
            if 'code' in result:
                return result

            def _timeout():
                if 'code' not in result:
                    result['timeout'] = True
                    sys.stderr.write(
                        f'portal request timeout after {timeout_s}s: '
                        f'{iface}.{method} expected_path={req_path} token={token}\n'
                    )
                self.loop.quit()
                return False
            timer = GLib.timeout_add_seconds(timeout_s, _timeout)
            self.loop.run()
            return result
        finally:
            if timer is not None and not result.get('timeout'):
                GLib.source_remove(timer)
            BUS.signal_unsubscribe(sub)

    def _sel(self, iface, method, base_opts, label):
        """Persistence belongs exclusively to RemoteDesktop.SelectDevices.

        Sending ScreenCast persistence options on a RemoteDesktop session is
        invalid, even when the backend supports persistent remote control.
        """
        def build(t, extra):
            d = dict(base_opts); d.update(extra); d['handle_token'] = GLib.Variant('s', t)
            return GLib.Variant('(oa{sv})', (self.session, d))
        extra = {}
        if iface == 'org.freedesktop.portal.RemoteDesktop' and method == 'SelectDevices':
            extra['persist_mode'] = GLib.Variant('u', 2)
            tok = _load_token()
            if tok:
                extra['restore_token'] = GLib.Variant('s', tok)
        try:
            return self._request(iface, method, lambda t: build(t, extra), _portal_token(label))
        except GLib.GError as e:
            if extra and ('persist' in str(e).lower() or 'restore' in str(e).lower()):
                self._persist_ok = False
                return self._request(iface, method, lambda t: build(t, {}), _portal_token(label + 'np'))
            raise

    def start(self):
        from accessibility_health import status as accessibility_status
        self.accessibility_setup = accessibility_status(enable=True)
        if BUS is None:
            raise RuntimeError(f'Wayland session D-Bus is unavailable: {BUS_ERROR or "unknown error"}')
        RD = 'org.freedesktop.portal.RemoteDesktop'
        SC = 'org.freedesktop.portal.ScreenCast'
        self._persist_ok = True
        app_id = os.environ.get('COMPUTERCTRL_APP_ID')
        if app_id:
            # Register before creating a portal session so remembered grants
            # have a stable application identity and a recognizable dialog name.
            self._call('org.freedesktop.host.portal.Registry', 'Register',
                       GLib.Variant('(sa{sv})', (app_id, {})))
        # 1. CreateSession — unique tokens for request vs session object paths
        sess_tok = _portal_token('sess')
        req_tok = _portal_token('cs')
        sys.stderr.write('portal: CreateSession…\n')
        try:
            r = self._request(RD, 'CreateSession',
                lambda t: GLib.Variant('(a{sv})', ({
                    'session_handle_token': GLib.Variant('s', sess_tok),
                    'handle_token': GLib.Variant('s', t)},)), req_tok)
        except GLib.GError as exc:
            from wlroots_protocol import unsupported_portal_error
            if unsupported_portal_error(exc): raise PortalUnavailable(str(exc)) from exc
            raise
        if r.get('code') not in (None, 0):
            # Response(2) alone is unspecified failure, not NotSupported.
            from wlroots_protocol import unsupported_portal_error
            if unsupported_portal_error(r.get('res', {})):
                raise PortalUnavailable(f'CreateSession not supported: {r}')
            raise RuntimeError(f'CreateSession failed: {r}')
        if not r.get('res') or 'session_handle' not in r['res']:
            raise RuntimeError(f'CreateSession failed: {r}')
        self.session = r['res']['session_handle']
        sys.stderr.write(f'portal: session={self.session}\n')
        # 2. SelectDevices (keyboard|pointer) + a ScreenCast source for abs motion
        sys.stderr.write('portal: SelectDevices…\n')
        self._sel(RD, 'SelectDevices', {'types': GLib.Variant('u', 3)}, 'dev')
        # cursor_mode: EMBEDDED(2) preferred for absolute pointer overlays; some
        # portal builds only accept METADATA(4), HIDDEN(1), or no cursor_mode at
        # all ("Unavailable cursor mode 2"). Fall back without aborting authorize.
        # multiple=True: dual-monitor setups need to pick one or both displays at Start.
        src_base = {
            'types': GLib.Variant('u', 1),  # MONITOR
            'multiple': GLib.Variant('b', True),
        }
        last_err = None
        for mode in (2, 4, 1, None):
            opts = dict(src_base)
            if mode is not None:
                opts['cursor_mode'] = GLib.Variant('u', mode)
            try:
                sys.stderr.write(f'portal: SelectSources cursor_mode={mode!r} multiple…\n')
                self._sel(SC, 'SelectSources', opts, f'src{mode if mode is not None else "x"}')
                last_err = None
                break
            except GLib.GError as e:
                last_err = e
                sys.stderr.write(f'portal: SelectSources mode={mode!r} failed: {e}\n')
                if 'cursor' in str(e).lower() or 'invalid' in str(e).lower() or 'multiple' in str(e).lower():
                    # Retry without multiple if compositor rejects it.
                    if 'multiple' in str(e).lower() and 'multiple' in opts:
                        opts.pop('multiple', None)
                        try:
                            self._sel(SC, 'SelectSources', opts, f'src{mode if mode is not None else "x"}nm')
                            last_err = None
                            break
                        except GLib.GError as e2:
                            last_err = e2
                            continue
                    continue
                raise
        if last_err is not None:
            # Last chance: no cursor_mode, no multiple
            try:
                self._sel(SC, 'SelectSources', {'types': GLib.Variant('u', 1)}, 'srcplain')
                last_err = None
            except GLib.GError as e:
                last_err = e
        if last_err is not None:
            raise last_err
        # 3. Start — first time the user approves; a restore_token (where the
        #    compositor supports it) resumes later sessions silently.
        # Dual-monitor: dialog may appear on either monitor — check both.
        sys.stderr.write(
            'portal: Start — approve Share screen + Remote control now '
            '(check BOTH monitors; select display(s) + Allow Remote Interaction)…\n'
        )
        r = self._request(RD, 'Start',
            lambda t: GLib.Variant('(osa{sv})', (self.session, '', {
                'handle_token': GLib.Variant('s', t)})), _portal_token('start'),
            timeout_s=180)
        if r.get('timeout'):
            raise RuntimeError('RemoteDesktop Start timed out waiting for user consent')
        res = r.get('res') or {}
        code = r.get('code')
        sys.stderr.write(f'portal: Start response code={code} keys={list(res.keys())}\n')
        if code != 0:
            raise RuntimeError(f'RemoteDesktop consent failed: response={code}')
        self.devices = int(res.get('devices', 0))
        self.started = True
        def on_closed(*_args):
            self.alive = False
            self.started = False
            self.devices = 0
            self.control.revoke('screen-permission-ended')
        BUS.signal_subscribe(PORTAL, 'org.freedesktop.portal.Session', 'Closed',
                             self.session, None, Gio.DBusSignalFlags.NONE, on_closed)
        streams = res.get('streams')
        if streams:
            self.streams = list(streams)
            self.stream = self.streams[self.selected_stream]
            self._parse_stream_geometry(self.stream)
        if self._persist_ok:
            _remember_usable_grant(res)
        return self.session

    def _parse_stream_geometry(self, stream):
        """Extract size/position from portal Start streams entry.

        Absolute pointer coords are relative to the ScreenCast stream origin,
        not the full virtual desktop — clamping + mapping need these.
        """
        self.stream_size = None
        self.stream_position = None
        try:
            props = stream[1] if isinstance(stream, (list, tuple)) and len(stream) > 1 else {}
            if not isinstance(props, dict):
                return
            size = props.get('logical_size') or props.get('size')
            if size is not None:
                # May be (w, h), [w, h], or nested variants already unpacked.
                if isinstance(size, (list, tuple)) and len(size) >= 2:
                    self.stream_size = (int(size[0]), int(size[1]))
            pos = props.get('position')
            if pos is not None and isinstance(pos, (list, tuple)) and len(pos) >= 2:
                self.stream_position = (int(pos[0]), int(pos[1]))
            if self.stream_size or self.stream_position:
                sys.stderr.write(
                    f'portal: stream geometry size={self.stream_size} '
                    f'position={self.stream_position}\n'
                )
        except Exception as e:
            sys.stderr.write(f'portal: stream geometry parse skipped: {e}\n')

    def shared_screens(self):
        screens = []
        for index, (node_id, props) in enumerate(self.streams):
            info = {'index': index, 'name': props.get('name') or f'Screen {index+1}',
                    'selected': index == self.selected_stream, 'nodeId': node_id,
                    'portalSize': list(props['size']) if props.get('size') else None,
                    'position': list(props['position']) if props.get('position') else None}
            if info['selected'] and self.frames is not None:
                meta = self.frames.meta()
                info['captureSize'] = [meta['width'], meta['height']] if meta.get('width') else None
            screens.append(info)
        return {'screens': screens, 'selectedIndex': self.selected_stream,
                'captureId': self.capture_id, 'coordinateSpace': 'selected-screenshot-pixels',
                'keyboardScope': 'active desktop window'}

    def require_control(self, renew=False):
        from control_lease import ControlError
        ctx = GLib.MainContext.default()
        while ctx.pending(): ctx.iteration(False)
        if not self.control_context:
            raise ControlError('control_required', 'Input requires an agent control lease')
        self.control.require(self.control_context.get('session'), self.control_context.get('lease'), renew=renew)
        if self.capture_recovery_required:
            raise ControlError('capture_recovery_required', 'Display/capture changed; recover capture and observe again before input')

    def invalidate_capture(self, reason):
        if reason in ('display-configuration-changed','capture-size-changed'):
            self.display_session_restart_required = True
        self.control.revoke(reason)
        self.capture_id = _portal_token('capture')
        self.capture_recovery_required = True
        self.capture_change_reason = reason
        self.last_pos = (0, 0)

    def watch_recovery(self):
        # These public notifications invalidate state only. Never change the
        # user's monitor configuration, prevent sleep or request new consent.
        try:
            BUS.signal_subscribe('org.gnome.Mutter.DisplayConfig', 'org.gnome.Mutter.DisplayConfig',
                'MonitorsChanged', '/org/gnome/Mutter/DisplayConfig', None, Gio.DBusSignalFlags.NONE,
                lambda *_: self.invalidate_capture('display-configuration-changed'))
            self.recovery_watchers['displayConfig'] = True
        except Exception:
            self.recovery_watchers['displayConfig'] = False
        try:
            system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            system.signal_subscribe('org.freedesktop.login1', 'org.freedesktop.login1.Manager',
                'PrepareForSleep', '/org/freedesktop/login1', None, Gio.DBusSignalFlags.NONE,
                lambda *args: self.invalidate_capture('suspend' if args[-1].unpack()[0] else 'resume'))
            self._system_bus = system
            self.recovery_watchers['sleep'] = True
        except Exception:
            self.recovery_watchers['sleep'] = False

    def check_capture_health(self):
        if self.frames is None or self.capture_recovery_required: return
        meta = self.frames.meta()
        dimensions = (meta.get('width'), meta.get('height'))
        if meta.get('error') or not meta.get('running'):
            self.invalidate_capture('capture-failed')
        elif all(dimensions):
            if self.capture_dimensions and self.capture_dimensions != dimensions:
                self.invalidate_capture('capture-size-changed')
            self.capture_dimensions = dimensions

    def recover_capture(self):
        if self.display_session_restart_required:
            raise RuntimeError('Display geometry changed. Resume screen access from the tray to refresh portal source metadata; reconnecting the old stream is insufficient.')
        if not self.alive or not self.started:
            raise RuntimeError('Screen permission ended; use Resume screen access. Recovery will not open a permission dialog.')
        self.capture_recovery_required = True
        self.stop_frame_buffer()
        self.capture_id = _portal_token('capture')
        self.start_frame_buffer()
        if self.frames is None or not self.frames.request_fresh(timeout=2):
            self.capture_recovery_required = True
            raise RuntimeError('Capture recovery failed; input remains blocked')
        self.capture_recovery_required = False
        self.capture_change_reason = None
        meta = self.frames.meta()
        self.capture_dimensions = (meta.get('width'), meta.get('height'))
        return {'recovered': True, 'captureId':self.capture_id, 'frame':self.frames.meta()}

    def select_screen(self, index):
        index = int(index)
        if not self.alive or not self.started:
            raise RuntimeError('Screen access has ended')
        if not 0 <= index < len(self.streams):
            raise ValueError('Screen is not among the sources approved for this session')
        if index == self.selected_stream:
            return self.shared_screens()
        previous = self.selected_stream
        self.stop_frame_buffer()
        try:
            self.selected_stream = index
            self.stream = self.streams[index]
            self._parse_stream_geometry(self.stream)
            self.start_frame_buffer()
            if self.frames is None or not self.frames.request_fresh(timeout=2):
                raise RuntimeError('Selected screen did not produce a frame')
        except Exception:
            self.stop_frame_buffer()
            self.selected_stream = previous
            self.stream = self.streams[previous]
            self._parse_stream_geometry(self.stream)
            self.start_frame_buffer()
            self.capture_id = _portal_token('capture')
            raise
        self.capture_id = _portal_token('capture')
        self.capture_dimensions = None
        self.last_pos = (0, 0)
        return self.shared_screens()

    def start_frame_buffer(self):
        """Attach a PipeWire consumer to the ScreenCast node (live eye).

        Best-effort: if GStreamer/pipewire is missing or the node refuses
        clients, input still works; status.frame reports the error.
        """
        if not self.stream or not self.session:
            return
        try:
            from stream_frame import StreamFrameBuffer, open_portal_pipewire_fd
        except Exception as e:
            sys.stderr.write(f'frame buffer import failed: {e}\n')
            return
        node_id = int(self.stream[0])
        fd = open_portal_pipewire_fd(BUS, self.session)
        buf = StreamFrameBuffer()
        try:
            buf.start(node_id, fd=fd)
            self.frames = buf
            sys.stderr.write(
                f'frame buffer: consuming pipewire node={node_id} '
                f'fd={"yes" if fd is not None else "no"}\n'
            )
        except Exception as e:
            sys.stderr.write(f'frame buffer start failed: {e}\n')
            try:
                if fd is not None:
                    os.close(fd)
            except Exception:
                pass
            self.frames = None

    def stop_frame_buffer(self):
        if self.frames is not None:
            try:
                self.frames.stop()
            except Exception:
                pass
            self.frames = None

    # --- input primitives (RemoteDesktop Notify* methods) --------------------
    def _node(self):
        return self.stream[0] if self.stream else 0

    def stream_bounds(self):
        """(w, h) of the absolute-pointer coordinate space, or None if unknown.

        Prefer live PipeWire frame size (matches what the agent sees), then
        portal Start stream props.
        """
        if self.frames is not None:
            try:
                meta = self.frames.meta()
                w, h = meta.get('width'), meta.get('height')
                if w and h and int(w) > 0 and int(h) > 0:
                    return int(w), int(h)
            except Exception:
                pass
        if self.stream_size and self.stream_size[0] > 0 and self.stream_size[1] > 0:
            return self.stream_size
        return None

    def clamp_to_stream(self, x, y):
        """Clamp absolute pointer target into the ScreenCast stream rect."""
        xf, yf = float(x), float(y)
        bounds = self.stream_bounds()
        if not bounds:
            return xf, yf
        w, h = bounds
        # Stay strictly inside the shared region — portal rejects out-of-range.
        max_x = max(0.0, float(w) - 1.0)
        max_y = max(0.0, float(h) - 1.0)
        return max(0.0, min(max_x, xf)), max(0.0, min(max_y, yf))

    def _move_abs_raw(self, x, y):
        """Single absolute warp (no animation). Clamped to stream bounds."""
        cx, cy = self.clamp_to_stream(x, y)
        self.last_pos_at = self.last_pos_scope = None
        # Mutter's legacy NotifyPointerMotionAbsolute consumes stream pixels,
        # but xdg-desktop-portal 1.20 validates against the logical stream size.
        # An in-range pixel anchor followed by logical relative motion covers
        # the full display without bypassing the approved portal session.
        mode = os.environ.get('COMPUTERCTRL_PORTAL_COORDINATES') or (
            'gnome-legacy' if 'gnome' in os.environ.get('XDG_CURRENT_DESKTOP','').lower() else 'logical')
        if mode == 'gnome-legacy' and self.stream_size:
            ax, ay = min(cx, self.stream_size[0]-1), min(cy, self.stream_size[1]-1)
            self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotionAbsolute',
                       GLib.Variant('(oa{sv}udd)', (self.session, {}, self._node(), ax, ay)))
            if (ax, ay) != (cx, cy):
                dx, dy = self.to_portal_coordinates(cx-ax, cy-ay)
                self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotion',
                           GLib.Variant('(oa{sv}dd)', (self.session, {}, dx, dy)))
            self.last_pos = (int(cx), int(cy))
            self.last_pos_at = __import__('time').monotonic()
            self.last_pos_scope = self.capture_id
            return
        px, py = self.to_portal_coordinates(cx, cy)
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotionAbsolute',
                   GLib.Variant('(oa{sv}udd)', (self.session, {}, self._node(), px, py)))
        self.last_pos = (int(cx), int(cy))
        self.last_pos_at = __import__('time').monotonic()
        self.last_pos_scope = self.capture_id

    def pointer_info(self):
        known = self.last_pos_at is not None and self.last_pos_scope == self.capture_id
        return {'x':self.last_pos[0], 'y':self.last_pos[1], 'positionKnown':known,
                'observed':False, 'source':'last-commanded-estimate',
                'ageMs':int((__import__('time').monotonic()-self.last_pos_at)*1000) if known else None,
                'warning':'Human pointer movement is not tracked; this is not an observed position.'}

    def to_portal_coordinates(self, x, y):
        """Public coordinates are screenshot pixels; Notify* takes logical units.

        GNOME fractional scaling makes these sizes different. Transform exactly
        once at the portal boundary, retaining screenshot pixels for paths and
        cursor feedback. Coordinates are local to the selected stream.
        """
        pixels, logical = self.stream_bounds(), self.stream_size
        if pixels and logical and all(v > 0 for v in (*pixels, *logical)):
            return float(x) * logical[0] / pixels[0], float(y) * logical[1] / pixels[1]
        return float(x), float(y)

    def move(self, x, y):
        # Human mode: curved path from last_pos. Robot: one absolute warp.
        # Style is read from env on each call so daemon restarts are not required.
        # Clamp target + path samples so dual-monitor / curve bend never leaves
        # the stream (avoids portal "Invalid position").
        from input_style import animate_move
        tx, ty = self.clamp_to_stream(x, y)
        bounds = self.stream_bounds()
        # Keep last_pos inside bounds so the path starts valid.
        if bounds and self.last_pos:
            lx, ly = self.clamp_to_stream(self.last_pos[0], self.last_pos[1])
            last = (int(lx), int(ly))
        else:
            last = self.last_pos
        animate_move(self._move_abs_raw, tx, ty, last_pos=last, bounds=bounds)

    def moverel(self, dx, dy):
        known = self.last_pos_at is not None and self.last_pos_scope == self.capture_id
        self.last_pos_at = self.last_pos_scope = None
        logical_dx, logical_dy = self.to_portal_coordinates(dx, dy)
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotion',
                   GLib.Variant('(oa{sv}dd)', (self.session, {}, logical_dx, logical_dy)))
        try:
            self.last_pos = (self.last_pos[0] + int(float(dx)), self.last_pos[1] + int(float(dy)))
            if known:
                self.last_pos_at = __import__('time').monotonic()
                self.last_pos_scope = self.capture_id
        except Exception:
            pass

    def button(self, btn, pressed):
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerButton',
                   GLib.Variant('(oa{sv}iu)', (self.session, {}, BTN.get(btn, 0x110), 1 if pressed else 0)))

    def click(self, x, y, btn='left', repeat=1):
        from input_style import click_hold_s, pre_click_s, sleep_s
        self.move(x, y)
        sleep_s(pre_click_s())
        for i in range(int(repeat)):
            self.button(btn, True)
            sleep_s(click_hold_s())
            self.button(btn, False)
            if i + 1 < int(repeat):
                sleep_s(0.06)

    def keycode(self, code, pressed):
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyKeyboardKeycode',
                   GLib.Variant('(oa{sv}iu)', (self.session, {}, int(code), 1 if pressed else 0)))

    def keysym(self, ks, pressed):
        # NotifyKeyboardKeysym: layout-INDEPENDENT — the compositor maps the
        # symbol to whatever keycode+modifier produces it on the current layout.
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyKeyboardKeysym',
                   GLib.Variant('(oa{sv}iu)', (self.session, {}, int(ks), 1 if pressed else 0)))

    def type(self, text):
        # Prefer keysyms (robust across physical/virtual keyboards + layouts, and
        # handles any unicode); fall back to the evdev keycode map if the
        # compositor lacks NotifyKeyboardKeysym.
        from input_style import key_delay_s, sleep_s
        if self._keysym_ok is not False:
            completed = 0
            try:
                for ch in text:
                    ks = char_to_keysym(ch)
                    self._chord([ks], self.keysym)
                    completed += 1
                    sleep_s(key_delay_s(ch))
                self._keysym_ok = True
                return
            except GLib.GError as exc:
                if completed or not any(word in str(exc) for word in ('UnknownMethod', 'NotSupported')):
                    raise  # Never replay text after a partial delivery/error.
                self._keysym_ok = False
        for ch in text:                            # keycode fallback (US layout)
            shifted = ch.isupper(); key = ch.lower()
            if ch in SHIFTMAP:
                shifted = True; key = SHIFTMAP[ch]
            base = KEYCODES.get(key) or KEYCODES.get(ch)
            if base is None:
                raise ValueError('Character unsupported by the legacy keycode backend; use paste')
            self._chord(([KEYCODES['shift']] if shifted else []) + [base], self.keycode)
            sleep_s(key_delay_s(ch))

    def _chord(self, codes, emit, hold=0):
        pressed = []
        try:
            for code in codes:
                emit(code, True)
                pressed.append(code)
            if hold:
                __import__('time').sleep(hold)
        finally:
            failed = sys.exc_info()[0] is not None
            release_error = None
            for code in reversed(pressed):
                try:
                    emit(code, False)
                except Exception as exc:
                    release_error = exc
            if release_error and not failed:
                raise release_error

    def key(self, seq):
        # Combos (ctrl+l, alt+Tab). Keysym path first, keycode fallback.
        from input_style import is_human
        parts = seq.split('+')
        if any(named_keysym(part) is None for part in parts):
            raise ValueError(f'unknown key in chord: {seq}')
        if self._keysym_ok is not False:
            try:
                syms = [named_keysym(p) for p in parts]
                if all(s is not None for s in syms):
                    self._chord(syms, self.keysym, .03 if is_human() else 0)
                    self._keysym_ok = True
                    return
            except GLib.GError as exc:
                if not any(word in str(exc) for word in ('UnknownMethod', 'NotSupported')):
                    raise
                self._keysym_ok = False
        codes = [KEYCODES.get(p if len(p) > 1 else p.lower()) for p in parts]
        if any(c is None for c in codes):
            raise ValueError('Chord unsupported by the legacy keycode backend')
        self._chord(codes, self.keycode, .03 if is_human() else 0)

    def scroll(self, amount):
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerAxisDiscrete',
                   GLib.Variant('(oa{sv}ui)', (self.session, {}, 0, -int(amount))))


SOCK = os.environ.get('COMPUTERCTRL_WL_SOCK') or os.path.join(runtime_dir(), 'wayland.sock')

# Wire protocol requires auth: "<token>\n<json>". Bare JSON is rejected.
LEGACY_PROTOCOL_ERR = (
    'client too old: upgrade computerctrl client; unauthenticated protocol removed'
)

def write_sock_token(path, token=None):
    """Write a per-session auth token 0600. Returns the token string.
    Raises on failure — callers must fail closed (never serve without a token)."""
    import binascii
    if token is None:
        token = binascii.hexlify(os.urandom(16)).decode()
    secure_write(path, token)
    # Verify we can read it back and mode is private enough
    with open(path) as f:
        got = f.read().strip()
    if got != token:
        raise RuntimeError(f'sock_token write verify failed at {path}')
    return token

def parse_authed_request(raw, sock_token):
    """Parse a client frame. Returns (body_str, None) on success, or
    (None, error_message) on auth/protocol failure. Never accepts bare JSON."""
    if sock_token is None:
        return None, 'auth unavailable: daemon has no token (fail-closed)'
    # Detect legacy bare-json (no leading token line)
    stripped = raw.strip()
    if '\n' not in raw and (stripped.startswith('[') or stripped.startswith('{')):
        return None, LEGACY_PROTOCOL_ERR
    tok, _, body = raw.partition('\n')
    body = body.strip()
    if not hmac.compare_digest(tok.encode("utf-8"), sock_token.encode("utf-8")):
        return None, 'auth'
    return body, None

# Input verbs blocked after emergency kill (observe still allowed).
_MUTATION_VERBS = frozenset({
    'move', 'moverel', 'click', 'type', 'key', 'scroll', 'drag',
    'ui_interact', 'focus_window', 'paste', 'select_screen',
})


def _kill_file_path() -> str:
    env = os.environ.get('COMPUTERCTRL_KILL_PATH')
    if env:
        return os.path.expanduser(env)
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR')
    if xdg_rt:
        return os.path.join(xdg_rt, 'computerctrl', 'kill')
    return os.path.join(state_dir(), 'kill')


def kill_latched() -> dict | None:
    """Return kill payload if the emergency latch is set."""
    import json as _json
    try:
        with open(_kill_file_path()) as f:
            data = _json.load(f)
        if data.get('killed'):
            return data
    except Exception:
        pass
    return None


_A11Y_REACHABLE_CACHE = {'checked_at': 0.0, 'ok': False}


def _a11y_bus_reachable():
    """Return True only when the session D-Bus exposes org.a11y.Bus.

    Avoids calling pyatspi/libdbind without a bus, because libdbind aborts the
    process via g_error() when no accessibility bus exists.
    """
    import time
    now = time.monotonic()
    if now - _A11Y_REACHABLE_CACHE['checked_at'] < 5.0:
        return _A11Y_REACHABLE_CACHE['ok']
    ok = False
    if os.environ.get('DBUS_SESSION_BUS_ADDRESS') or os.environ.get('AT_SPI_BUS_ADDRESS'):
        try:
            from accessibility_health import status as a11y_status
            ok = bool(a11y_status().get('available'))
        except (ImportError, OSError, RuntimeError, ValueError):
            ok = False
    _A11Y_REACHABLE_CACHE['checked_at'] = now
    _A11Y_REACHABLE_CACHE['ok'] = ok
    return ok


def _active_app_context():
    """Return (app_name, window_title) of the currently focused desktop window, or (None, None)."""
    if not _a11y_bus_reachable():
        return None, None
    try:
        from desktop_accessibility import active_window
        win = active_window()
        if isinstance(win, dict):
            return win.get('app') or None, win.get('name') or None
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return None, None


def _enforce_app_permission(verb, context):
    """Enforce per-app allowlist / protected-app blocklist from local settings."""
    from control_lease import ControlError
    import settings_store
    cfg = settings_store.load_settings()
    if cfg['allowAnyApplication'] and not cfg['blockedApplications']:
        return ''
    app_name, window_title = _active_app_context()
    verdict = settings_store.check_app_permission(app_name, window_title, cfg)
    if not verdict['allowed']:
        if verdict.get('code') == 'app_not_approved':
            settings_store.record_pending_approval(
                verdict.get('app') or '',
                window_title or '',
                context.get('session') or '',
            )
        raise ControlError(verdict['code'], verdict['message'])
    return verdict.get('app') or ''


def dispatch(r, argv, context=None):
    from control_lease import ControlError
    import settings_store
    context = context or {}
    r.control_context = context
    verb = argv[0] if argv else ''
    mutation = bool(argv) and verb in _MUTATION_VERBS
    audited = mutation or verb in ('control_claim', 'control_release', 'kill', 'clear_kill')
    active_app = ''
    try:
        r.check_capture_health()
        if mutation or verb == 'recover_capture':
            if r.killed or kill_latched():
                r.control.revoke('emergency-stop')
                raise ControlError('killed', 'Emergency stop is active; resume from ComputerCtrl')
            if not r.alive or not r.started:
                raise ControlError('permission_ended', 'Screen access has ended')
            if mutation:
                r.require_control(renew=True)
                active_app = _enforce_app_permission(verb, context)
                if verb in ('type', 'key', 'paste') and any(context.get('focus') or []):
                    from desktop_accessibility import require_focus
                    require_focus(*context['focus'])
            else:
                r.control.require(context.get('session'), context.get('lease'))
        if mutation and r.frames is not None:
            r.frames.touch()
        result = _dispatch(r, argv)
        if audited:
            try:
                settings_store.record_audit(
                    verb,
                    session=context.get('session') or '',
                    ok=not (isinstance(result, dict) and result.get('ok') is False),
                    app=active_app,
                    args=argv[1:],
                    error=(result.get('message') or result.get('error'))
                    if isinstance(result, dict) and result.get('ok') is False
                    else None,
                )
            except OSError:
                pass
        return result
    except Exception as exc:
        if audited:
            try:
                settings_store.record_audit(
                    verb,
                    session=context.get('session') or '',
                    ok=False,
                    app=active_app,
                    args=argv[1:],
                    error=str(exc),
                )
            except OSError:
                pass
        raise
    finally:
        if mutation and r.frames is not None:
            r.frames.touch(after_input=True)
        r.control_context = None


def _dispatch(r, argv):
    """Execute one input verb against an already-started session."""
    verb = argv[0]
    context = r.control_context or {}
    if verb == 'control_claim':
        if r.killed or kill_latched() or not r.started or not r.alive:
            raise RuntimeError('Start or resume screen access before claiming control')
        return r.control.claim(context.get('session'), context.get('lease'),
                               argv[1] if len(argv)>1 else None, float(argv[2]) if len(argv)>2 else 60)
    if verb in ('control_check', 'control_renew'):
        return r.control.require(context.get('session'), context.get('lease'))
    if verb == 'control_release':
        return r.control.release(context.get('session'), context.get('lease'))
    if verb == 'control_status':
        return r.control.status(context.get('session'), context.get('lease'))
    if verb == 'settings_get':
        import settings_store
        return {
            'settings': settings_store.load_settings(),
            'pendingApprovals': settings_store.list_pending_approvals(),
        }
    if verb == 'settings_set':
        import json as _json
        import settings_store
        patch = _json.loads(argv[1]) if len(argv) > 1 else {}
        return {'settings': settings_store.update_settings(patch)}
    if verb == 'clear_kill':
        r.killed = False
        try:
            kp = _kill_file_path()
            if os.path.exists(kp):
                os.unlink(kp)
        except OSError:
            pass
        return {'ok': True, 'killed': False}
    if verb == 'recover_capture':
        return r.recover_capture()
    if verb == 'ui_interact':
        from desktop_accessibility import interact
        return interact(*argv[1:5], before_action=r.require_control)
    if verb == 'focus_window':
        from gnome_windows import focus_window
        return focus_window(argv[1], r.key, before_action=r.require_control)
    if verb == 'paste':
        import subprocess
        result = subprocess.run(['wl-copy','--type','text/plain;charset=utf-8'], input=argv[1].encode(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if result.returncode:
            raise RuntimeError('Clipboard ownership failed; no paste key was sent')
        r.key(argv[2] if len(argv)>2 else 'ctrl+v')
        return {'accepted':True}
    # Emergency stop: block mutations; allow status/frame/cursorpos/kill.
    if verb in _MUTATION_VERBS:
        if getattr(r, 'killed', False) or kill_latched():
            r.killed = True
            return {
                'ok': False,
                'error': 'killed',
                'message': (
                    'ComputerCTRL emergency stop is active. '
                    'Clear with: python3 hud_overlay.py clear '
                    '(or restart the daemon after clearing the kill latch).'
                ),
            }
    if verb == 'kill':
        reason = argv[1] if len(argv) > 1 else 'daemon'
        r.killed = True
        r.control.revoke('emergency-stop')
        try:
            from hud_overlay import trigger_kill
            return {'ok': True, **trigger_kill(reason, notify=False)}
        except Exception:
            # Minimal latch without importing HUD
            import json as _json
            path = _kill_file_path()
            parent = os.path.dirname(path)
            if parent:
                ensure_dir(parent)
            payload = {'killed': True, 'reason': reason, 'at': int(__import__('time').time() * 1000)}
            open(path, 'w').write(_json.dumps(payload))
            return {'ok': True, **payload}
    if verb == 'move':      r.move(argv[1], argv[2])
    elif verb == 'moverel': r.moverel(argv[1], argv[2])
    elif verb == 'click':   r.click(argv[1], argv[2], argv[3] if len(argv) > 3 else 'left',
                                    argv[4] if len(argv) > 4 else 1)
    elif verb == 'type':    r.type(argv[1])
    elif verb == 'key':     r.key(argv[1])
    elif verb == 'scroll':  r.scroll(argv[1])
    elif verb == 'drag':
        x1, y1, x2, y2 = argv[1:5]
        r.move(x1, y1); r.button('left', True)
        try:
            import time
            dnd = len(argv) > 5 and argv[5] == '1'
            if dnd:
                time.sleep(.15)
            for i in range(1, 21):
                r.move(round(int(x1)+(int(x2)-int(x1))*i/20), round(int(y1)+(int(y2)-int(y1))*i/20))
                time.sleep(.025 if dnd else .008)
            if dnd:
                time.sleep(.3)
        finally:
            r.button('left', False)
    elif verb == 'cursorpos':
        return r.pointer_info()
    elif verb == 'frame_region':
        if not r.alive or not r.started or r.frames is None or r.capture_recovery_required:
            return {'ok':False, 'error':'capture_unavailable_or_recovery_required'}
        meta = r.frames.meta()
        if meta.get('error') or not meta.get('running'):
            return {'ok':False,'error':'capture_unavailable'}
        pointer = r.pointer_info()
        automatic = argv[2:4] == ['auto','auto']
        if automatic:
            if not pointer['positionKnown'] or pointer['ageMs'] > 30000:
                return {'ok':False,'error':'pointer_anchor_unavailable',
                        'message':'Supply x/y, or move the pointer first. No recent commanded position is available.'}
            center = (pointer['x'],pointer['y'])
        else:
            center = (int(argv[2]),int(argv[3]))
        result = r.frames.save_png(argv[1],center=center,crop_size=(int(argv[4]),int(argv[5])))
        return {**result,'captureId':r.capture_id,'screenIndex':r.selected_stream,
                'pointer':pointer,'anchor':{'x':center[0],'y':center[1],
                'source':'last-commanded-estimate' if automatic else 'explicit-coordinate'}}
    elif verb == 'frame_meta':
        if r.frames is None:
            return {'hasFrame': False, 'running': False, 'source': None,
                    'error': 'frame_buffer_unavailable'}
        return {**r.frames.meta(), 'captureId': r.capture_id, 'screenIndex': r.selected_stream}
    elif verb == 'screens':
        return r.shared_screens()
    elif verb == 'select_screen':
        return r.select_screen(argv[1])
    elif verb == 'frame':
        # ["frame", "/abs/or/rel/out.png", fmt?, max_width?] — copy latest PipeWire frame to disk.
        if not r.alive or not r.started:
            return {'ok': False, 'error': 'session_closed'}
        if r.frames is None:
            return {'ok': False, 'error': 'frame_buffer_unavailable'}
        meta = r.frames.meta()
        if meta.get('error') or not meta.get('running'):
            return {'ok': False, 'error': 'capture_unavailable', 'frame': meta}
        path = argv[1] if len(argv) > 1 else os.path.join(state_dir(), 'frame.png')
        image_format = argv[2] if len(argv) > 2 and argv[2] else 'png'
        max_width = int(argv[3]) if len(argv) > 3 and argv[3] else None
        extra = {}
        if image_format != 'png':
            extra['image_format'] = image_format
        if max_width is not None:
            extra['max_width'] = max_width
        return {**r.frames.save_png(path, **extra), 'captureId': r.capture_id, 'screenIndex': r.selected_stream}
    elif verb == 'status':
        from accessibility_health import status as accessibility_status
        try:
            from input_style import humanize_info
            style = humanize_info()
        except Exception:
            style = {}
        frame = None
        if r.frames is not None:
            try:
                frame = r.frames.meta()
            except Exception as e:
                frame = {'error': str(e)}
        kl = kill_latched()
        bounds = r.stream_bounds() if hasattr(r, 'stream_bounds') else None
        active = bool(r.started and r.alive)
        input_backend = getattr(r, 'input_backend', 'portal')
        try:
            import settings_store
            cfg = settings_store.load_settings()
            pending_count = len(settings_store.list_pending_approvals())
            settings_summary = {
                'allowAnyApplication': cfg['allowAnyApplication'],
                'approvedCount': len(cfg['approvedApplications']),
                'blockedCount': len(cfg['blockedApplications']),
                'pendingApprovals': pending_count,
                'inputStyle': cfg['inputStyle'],
            }
        except (ImportError, OSError, ValueError):
            settings_summary = None
        return {'daemonAlive': True, 'portalSession': bool(r.session and active),
                'inputSession': active, 'inputBackend': input_backend,
                'captureBackend': getattr(r, 'capture_backend', 'screencast'),
                'consentRequired': input_backend == 'portal',
                'killHotkey': getattr(r, 'hotkey_status', None),
                'hud': {'enabled': getattr(r, 'hud_enabled', False),
                        'running': bool(getattr(r, 'hud_process', None) and r.hud_process.poll() is None)},
                'glow': {'enabled': getattr(r, 'glow_enabled', False),
                         'running': bool(getattr(r, 'glow_process', None) and r.glow_process.poll() is None)},
                'accessibility': accessibility_status(),
                'settings': settings_summary,
                'inputAuthorised': bool(r.started and r.alive and r.devices & 1),
                'control':r.control.status(context.get('session'), context.get('lease')),
                'captureRecoveryRequired':r.capture_recovery_required,
                'sessionRestartRequired':r.display_session_restart_required,
                'captureChangeReason':r.capture_change_reason,
                'recoveryWatchers':r.recovery_watchers,
                'grantedDevices': r.devices, 'deliveryVerified': False,
                'deliveryVerification': 'type/paste verify focused-field text or screenshot OCR; other actions require readback',
                'coordinateSpace': 'screenshot-pixels',
                'sharedScreens': r.shared_screens(),
                'portalReportedSize': list(r.stream_size) if r.stream_size else None,
                'alive': r.alive, 'stream': r.stream and r.stream[0],
                'cursor': list(r.last_pos), 'session': bool(r.session or (input_backend == 'wlroots' and active)),
                'kbd': {None: 'untried', True: 'keysym', False: 'keycode'}[r._keysym_ok],
                'inputStyle': style,
                'frame': frame,
                'streamSize': list(bounds) if bounds else (
                    list(r.stream_size) if getattr(r, 'stream_size', None) else None),
                'streamPosition': list(r.stream_position) if getattr(r, 'stream_position', None) else None,
                'killed': bool(getattr(r, 'killed', False) or kl),
                'kill': kl}
    else:
        raise ValueError(f'unknown verb {verb}')


def _session_id():
    return os.environ.get('COMPUTERCTRL_SESSION_ID') or f'daemon-{os.getpid()}'

def daemon():
    """Hold ONE consented RemoteDesktop session and serve input verbs over a Unix
    socket, so a whole automation run costs a single consent dialog instead of
    one per keystroke. Commands are JSON arrays: ["move","960","540"].
    Auth is mandatory (fail-closed): "<token>\\n<json>".

    Exclusive session lock (session_lock.py) ensures only one live input driver
    holds the desktop at a time. Re-entrant for the same COMPUTERCTRL_SESSION_ID.
    """
    import atexit
    import signal
    import socket, json
    # Resolve helper next to this file so packaged installs and cwd-runs both work.
    _here = os.path.dirname(os.path.abspath(__file__))
    if _here not in sys.path:
        sys.path.insert(0, _here)
    import session_lock

    sid = _session_id()
    acq = session_lock.acquire(sid, holder='wayland-daemon')
    if acq.get('kind') == 'blocked':
        msg = acq.get('message') or (
            f'ComputerCTRL input locked by session {acq.get("by")!r} '
            f'(pid {acq.get("pid")})'
        )
        sys.stderr.write(msg + '\n')
        print('DAEMON_LOCKED', flush=True)
        return 1

    def _release_lock():
        try:
            session_lock.release(sid)
        except Exception:
            pass
    atexit.register(_release_lock)
    # systemd sends SIGTERM; exit normally so cleanup releases the session lock.
    def stop_signal(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)

    import settings_store
    saved_cfg = settings_store.load_settings()
    if not os.environ.get('COMPUTERCTRL_WAYLAND_INPUT') and saved_cfg.get('waylandInputMode') in ('auto', 'portal', 'wlroots'):
        os.environ['COMPUTERCTRL_WAYLAND_INPUT'] = saved_cfg['waylandInputMode']

    try:
        r = start_remote()
    except (RuntimeError, GLib.GError) as exc:
        sys.stderr.write(f'INPUT_NOT_AUTHORISED: {exc}; approve display + Allow Remote Interaction.\n')
        _release_lock()
        return 1
    if hasattr(r, 'close'):
        atexit.register(r.close)
    ensure_dir(os.path.dirname(SOCK) or runtime_dir())
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    # Per-session token: this daemon controls the whole desktop, so gate the
    # socket. 0600 on the socket already limits it to this Unix user; the token
    # adds defense-in-depth against other same-user processes. Written 0600 to
    # the state dir; the computerctrl client reads it and prefixes each command.
    # Fail-closed: if the token cannot be created, refuse to serve.
    tf = os.path.join(STATE_DIR, 'sock_token')
    try:
        sock_token = write_sock_token(tf)
    except Exception as e:
        sys.stderr.write(f'FATAL: cannot create sock auth token under {STATE_DIR}: {e}\n'
                         'Daemon refuses to serve without authentication '
                         '(fail-closed). Fix permissions on the state dir and retry.\n')
        print('DAEMON_AUTH_FAIL', flush=True)
        _release_lock()
        return 1
    # Fresh and restored sessions must both grant input and a screen stream.
    # If the dialog wasn't approved we may get a hollow session:
    # stream=None and every Notify* call fails "not allowed". Detect that up front
    # so we don't advertise READY on a dead session.
    if (r.input_backend == 'portal' and r.stream is None) or not (r.devices & 1):
        sys.stderr.write('HOLLOW_SESSION: missing screen stream or keyboard grant — the consent '
                         'dialog was not approved (or only partly). Absolute '
                         'pointer + input will fail. Re-run and approve the '
                         'GNOME share-screen/remote-control prompt.\n')
        print('DAEMON_HOLLOW', flush=True)
        _release_lock()
        return 1
    # Live eye: consume the same PipeWire node used for absolute pointer so
    # agents can grab fresh frames without a portal Screenshot each tick.
    try:
        r.start_frame_buffer()
    except Exception as e:
        sys.stderr.write(f'frame buffer optional start error: {e}\n')
    def _stop_frames():
        try:
            r.stop_frame_buffer()
        except Exception:
            pass
    atexit.register(_stop_frames)

    # Clear a previous session's latch before starting listeners; a fresh
    # hotkey press after this point must never be cleared by daemon/HUD startup.
    if os.environ.get('COMPUTERCTRL_HUD_KEEP_KILL', '').strip() not in ('1', 'true', 'yes'):
        try:
            kp = _kill_file_path()
            if os.path.exists(kp): os.unlink(kp)
        except Exception:
            pass
    r.killed = False

    # Emergency-stop: global keyboard chord (primary) + optional HUD banner.
    # COMPUTERCTRL_HUD=0 disables banner; hotkey listener still starts unless
    # COMPUTERCTRL_HOTKEY=0.
    hud_proc = None
    hud_env = os.environ.get('COMPUTERCTRL_HUD')
    if hud_env is not None and hud_env.strip() != '':
        want_hud = hud_env.strip().lower() not in ('0', 'false', 'no', 'off')
    else:
        want_hud = bool(saved_cfg.get('hudEnabled', True))
    want_hotkey = os.environ.get('COMPUTERCTRL_HOTKEY', '1').strip().lower() not in (
        '0', 'false', 'no', 'off',
    )
    r.hud_enabled = want_hud
    r.hotkey_status = {'enabled': want_hotkey, 'nativeWayland': 'disabled' if not want_hotkey else 'pending'}
    if want_hotkey:
        try:
            from kill_hotkey import start_listeners, chord_label

            def _on_kill():
                r.killed = True
                r.control.revoke('emergency-stop')
                try:
                    from hud_overlay import trigger_kill
                    trigger_kill('hotkey', notify=False)
                except Exception:
                    pass
                sys.stderr.write('EMERGENCY STOP: kill hotkey latched — input blocked\n')

            hot = start_listeners(on_kill=_on_kill)
            r.hotkey_status = hot
            sys.stderr.write(
                f'hotkey: {chord_label()} backends={hot.get("backends")}\n'
            )
        except Exception as e:
            sys.stderr.write(f'hotkey: start failed: {e}\n')
    if want_hud:
        try:
            import subprocess
            hud_script = os.path.join(_here, 'hud_overlay.py')
            if os.path.isfile(hud_script):
                # HUD also starts its own listeners; daemon already has them.
                # Pass COMPUTERCTRL_HOTKEY=0 to HUD to avoid double-grab conflicts.
                env = os.environ.copy()
                env['COMPUTERCTRL_HOTKEY'] = '0'  # daemon owns global grab
                env['COMPUTERCTRL_HUD_KEEP_KILL'] = '1'  # daemon owns latch reset
                hud_proc = subprocess.Popen(
                    [sys.executable, '-u', hud_script],
                    stdout=subprocess.DEVNULL,
                    stderr=None,
                    start_new_session=True,
                    env=env,
                )
                r.hud_process = hud_proc
                sys.stderr.write(f'hud: started pid={hud_proc.pid}\n')
        except Exception as e:
            sys.stderr.write(f'hud: start failed: {e}\n')

    glow_proc = None
    glow_env = os.environ.get('COMPUTERCTRL_GLOW')
    if glow_env is not None and glow_env.strip() != '':
        want_glow = glow_env.strip().lower() not in ('0', 'false', 'no', 'off')
    else:
        want_glow = saved_cfg.get('screenGlow', 'active') != 'off'
    r.glow_enabled = want_glow
    if want_glow and os.environ.get('DISPLAY'):
        try:
            import subprocess
            glow_script = os.path.join(_here, 'screen_glow.py')
            if os.path.isfile(glow_script):
                glow_proc = subprocess.Popen(
                    [sys.executable, '-u', glow_script],
                    stdout=subprocess.DEVNULL,
                    stderr=None,
                    start_new_session=True,
                    env=os.environ.copy(),
                )
                r.glow_process = glow_proc
                sys.stderr.write(f'glow: started pid={glow_proc.pid}\n')
        except Exception as e:
            sys.stderr.write(f'glow: start failed: {e}\n')

    def _stop_glow():
        nonlocal glow_proc
        if glow_proc is not None and glow_proc.poll() is None:
            try:
                glow_proc.terminate()
            except Exception:
                pass
        glow_proc = None
    atexit.register(_stop_glow)

    def _stop_hud():
        nonlocal hud_proc
        if hud_proc is not None and hud_proc.poll() is None:
            try:
                hud_proc.terminate()
            except Exception:
                pass
        hud_proc = None
        try:
            os.unlink(os.path.join(
                os.environ.get('XDG_RUNTIME_DIR') or '/tmp',
                'computerctrl', 'hud.json',
            ))
        except Exception:
            pass
    atexit.register(_stop_hud)

    r.watch_recovery()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    def _close_socket():
        srv.close()
        try:
            os.unlink(SOCK)
        except FileNotFoundError:
            pass
    atexit.register(_close_socket)
    try: os.chmod(SOCK, 0o600)                       # this Unix user only
    except Exception: pass
    srv.listen(8)
    srv.settimeout(0.25)                            # service revocation signals while idle
    sys.stderr.write(f'stream={r.stream and r.stream[0]} session={sid}\n')
    print('DAEMON_READY', flush=True)
    while True:
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            # Do not inject input while idle; drain portal signals on the next tick.
            if kill_latched():
                r.killed = True
            continue
        try:
            conn.settimeout(2)
            # Stream sockets can split requests. Bound size and elapsed read
            # time; accept complete JSON from both new and legacy clients.
            chunks = bytearray()
            import time
            deadline = time.monotonic() + 2
            while True:
                conn.settimeout(max(.01, deadline - time.monotonic()))
                part = conn.recv(65536)
                if not part:
                    break
                chunks.extend(part)
                if len(chunks) > 1024 * 1024:
                    raise ValueError('request exceeds 1 MiB')
                try:
                    raw = chunks.decode()
                    token, separator, body = raw.partition('\n')
                    if separator and (body.strip() == '__quit__' or json.loads(body) is not None):
                        break
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError('incomplete request')
            raw = chunks.decode()
            body, err = parse_authed_request(raw, sock_token)
            if err is not None:
                conn.sendall(('err ' + err).encode()); conn.close(); continue
            if body in ('__quit__', ''):
                conn.sendall(b'ok\n'); conn.close()
                if body == '__quit__':
                    break
                continue
            if kill_latched():
                r.killed = True
            request = json.loads(body)
            context = {}
            if isinstance(request, dict):
                if request.get('protocol') != 2:
                    raise ValueError('Unsupported control protocol')
                context = {'session':request.get('session'), 'lease':request.get('lease'), 'focus':request.get('focus')}
                request = request.get('args')
            if not isinstance(request, list) or not request or not all(isinstance(v, str) for v in request):
                raise ValueError('Expected a nonempty array of strings')
            result = dispatch(r, request, context)
            conn.sendall(('ok ' + json.dumps(result)).encode() if result is not None else b'ok\n')
        except Exception as e:
            try:
                from control_lease import ControlError
                if isinstance(e, ControlError):
                    conn.sendall(('ok '+json.dumps({'ok':False,'error':e.code,'message':str(e)})).encode())
                else:
                    conn.sendall(('err ' + str(e)).encode())
            except OSError:
                pass  # A disconnected client must not terminate the daemon.
        finally:
            conn.close()
    _stop_hud()
    _stop_frames()
    _release_lock()
    return 0


def main(argv):
    if not argv:
        print('usage: wayland_input.py <verb|daemon|size> [args]'); return 2
    verb = argv[0]
    if verb == 'size':
        print('portal'); return 0
    if verb == 'daemon':
        return daemon() or 0
    r = start_remote(allow_wlroots=False)
    try:
        lease = r.control.claim('oneshot')
        dispatch(r, argv, {'session':'oneshot', 'lease':lease['leaseToken']})
    finally:
        if hasattr(r, 'close'): r.close()
    return 0


def main_entry():
    """Console-script entry for `pip install -e .`."""
    return main(sys.argv[1:])


if __name__ == '__main__':
    sys.exit(main_entry())
