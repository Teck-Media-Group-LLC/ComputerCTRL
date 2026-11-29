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
from __future__ import annotations

import sys, os
try:
    from gi.repository import Gio, GLib
except (ImportError, ModuleNotFoundError):
    # Keep pure path/auth/dispatch helpers importable on macOS and in display-
    # free test environments. Instantiating the Wayland backend still fails
    # clearly without PyGObject.
    Gio = GLib = None

PORTAL = 'org.freedesktop.portal.Desktop'
PATH = '/org/freedesktop/portal/desktop'
BUS = Gio.bus_get_sync(Gio.BusType.SESSION, None) if Gio is not None else None

# keysym-ish name -> evdev keycode for common keys (extend as needed). Absolute
# keycodes are Linux input-event codes (see linux/input-event-codes.h).
KEYCODES = {
    # Linux evdev keycodes (KEY_*). NOTE: Escape is 1, not 9 (9 is KEY_8) — an
    # earlier off-by-that bug made every "Escape" type an 8.
    'Return': 28, 'Enter': 28, 'Tab': 15, 'Escape': 1, 'space': 57, ' ': 57, 'BackSpace': 14,
    'Delete': 111, 'Up': 103, 'Down': 108, 'Left': 105, 'Right': 106, 'Home': 102,
    'End': 107, 'ctrl': 29, 'shift': 42, 'alt': 56, 'super': 125,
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
for row, base in zip(ROWS, BASES):
    for i, ch in enumerate(row):
        KEYCODES[ch] = base + i
BTN = {'left': 0x110, 'middle': 0x112, 'right': 0x111}   # BTN_LEFT/RIGHT/MIDDLE

# XKB keysyms — layout-INDEPENDENT symbol codes (the robust keyboard path).
# Printable-ASCII & Latin-1 keysyms equal the codepoint; other unicode is
# 0x01000000+codepoint; named keys use standard XKB values. The compositor maps
# each to the right keycode+modifiers on the CURRENT layout, so this survives
# keyboard/layout changes (physical or virtual) — unlike raw evdev keycodes.
KEYSYMS = {
    'Return': 0xff0d, 'Enter': 0xff0d, 'Tab': 0xff09, 'Escape': 0xff1b, 'BackSpace': 0xff08,
    'Delete': 0xffff, 'space': 0x20, ' ': 0x20, 'Up': 0xff52, 'Down': 0xff54, 'Left': 0xff51,
    'Right': 0xff53, 'Home': 0xff50, 'End': 0xff57, 'PageUp': 0xff55, 'PageDown': 0xff56,
    'Insert': 0xff63, 'ctrl': 0xffe3, 'control': 0xffe3, 'shift': 0xffe1, 'alt': 0xffe9,
    'super': 0xffeb, 'meta': 0xffeb,
}
for _i in range(1, 13):
    KEYSYMS[f'F{_i}'] = 0xffbe + (_i - 1)   # F1..F12

def char_to_keysym(c):
    o = ord(c)
    return o if o < 0x100 else 0x01000000 + o

def named_keysym(name):
    if name in KEYSYMS:
        return KEYSYMS[name]
    if len(name) == 1:
        return char_to_keysym(name)
    return KEYSYMS.get(name.lower())

# Standing RemoteDesktop grant: the portal returns a restore_token on first
# approval; save it so later sessions resume without a fresh dialog. This IS the
# persistent "the agent may drive the desktop" permission — revoke it any time in
# GNOME Settings > Privacy > Screen Sharing / Remote Desktop.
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
        return open(TOKEN_FILE).read().strip() or None
    except Exception:
        return None

def _save_token(tok):
    if not tok:
        return
    try:
        secure_write(TOKEN_FILE, tok)
    except Exception:
        pass


def _portal_token(prefix='wc'):
    """Unique portal handle_token (portal-legal: [A-Za-z0-9_])."""
    import binascii
    return f'{prefix}_{binascii.hexlify(os.urandom(8)).decode()}'

class Remote:
    def __init__(self):
        self.session = None
        self.stream = None           # (node_id, {props})
        self.stream_size = None      # (w, h) from portal Start streams props
        self.stream_position = None  # (x, y) desktop origin of shared monitor
        # None keeps pure coordinate/auth helpers testable on non-Linux hosts;
        # portal operations still require Gio/GLib and are never selected by
        # the native macOS backend.
        self.loop = GLib.MainLoop() if GLib is not None else None
        self.last_pos = (0, 0)       # last commanded pointer position (cursor feedback)
        self.alive = True            # cleared when the compositor revokes the session
        self._keysym_ok = None       # None=untried, True=works, False=fall back to keycodes
        self.frames = None           # StreamFrameBuffer | None (live PipeWire eye)
        self.killed = False          # emergency stop latch

    def _call(self, iface, method, params):
        try:
            return BUS.call_sync(PORTAL, PATH, iface, method, params,
                                 None, Gio.DBusCallFlags.NONE, -1, None)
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
            GLib.timeout_add_seconds(timeout_s, _timeout)
            self.loop.run()
            return result
        finally:
            BUS.signal_unsubscribe(sub)

    def _sel(self, iface, method, base_opts, label):
        """SelectDevices/SelectSources, attempting a persistent (restore_token +
        persist_mode) grant first and falling back if the compositor refuses.
        GNOME rejects persistence for RemoteDesktop sessions ("cannot persist" —
        by design), so there it silently uses a normal per-session grant; KDE /
        wlroots that DO support persistence get a restore_token back for silent
        resume. Either way the input works after one approval."""
        def build(t, extra):
            d = dict(base_opts); d.update(extra); d['handle_token'] = GLib.Variant('s', t)
            return GLib.Variant('(oa{sv})', (self.session, d))
        tok = _load_token()
        extra = {'persist_mode': GLib.Variant('u', 2)}
        if tok:
            extra['restore_token'] = GLib.Variant('s', tok)
        try:
            return self._request(iface, method, lambda t: build(t, extra), _portal_token(label))
        except GLib.GError as e:
            if 'persist' in str(e).lower() or 'restore' in str(e).lower():
                self._persist_ok = False
                return self._request(iface, method, lambda t: build(t, {}), _portal_token(label + 'np'))
            raise

    def start(self):
        RD = 'org.freedesktop.portal.RemoteDesktop'
        SC = 'org.freedesktop.portal.ScreenCast'
        self._persist_ok = True
        # 1. CreateSession — unique tokens for request vs session object paths
        sess_tok = _portal_token('sess')
        req_tok = _portal_token('cs')
        sys.stderr.write('portal: CreateSession…\n')
        r = self._request(RD, 'CreateSession',
            lambda t: GLib.Variant('(a{sv})', ({
                'session_handle_token': GLib.Variant('s', sess_tok),
                'handle_token': GLib.Variant('s', t)},)), req_tok)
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
        streams = res.get('streams')
        if streams:
            self.stream = streams[0]                     # (node_id, props{size,position})
            self._parse_stream_geometry(self.stream)
        if self._persist_ok:
            _save_token(res.get('restore_token'))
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
            size = props.get('size')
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
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotionAbsolute',
                   GLib.Variant('(oa{sv}udd)', (self.session, {}, self._node(), cx, cy)))
        self.last_pos = (int(cx), int(cy))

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
        self._call('org.freedesktop.portal.RemoteDesktop', 'NotifyPointerMotion',
                   GLib.Variant('(oa{sv}dd)', (self.session, {}, float(dx), float(dy))))
        try:
            self.last_pos = (self.last_pos[0] + int(float(dx)), self.last_pos[1] + int(float(dy)))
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
            try:
                for ch in text:
                    ks = char_to_keysym(ch)
                    self.keysym(ks, True); self.keysym(ks, False)
                    sleep_s(key_delay_s(ch))
                self._keysym_ok = True
                return
            except GLib.GError:
                self._keysym_ok = False           # method unsupported -> fall through
        for ch in text:                            # keycode fallback (US layout)
            shifted = ch.isupper(); key = ch.lower()
            if ch in SHIFTMAP:
                shifted = True; key = SHIFTMAP[ch]
            base = KEYCODES.get(key) or KEYCODES.get(ch)
            if base is None:
                sys.stderr.write(f'type: no keycode for {ch!r} (skipped)\n'); continue
            if shifted: self.keycode(KEYCODES['shift'], True)
            self.keycode(base, True); self.keycode(base, False)
            if shifted: self.keycode(KEYCODES['shift'], False)
            sleep_s(key_delay_s(ch))

    def key(self, seq):
        # Combos (ctrl+l, alt+Tab). Keysym path first, keycode fallback.
        from input_style import is_human, sleep_s
        parts = seq.split('+')
        if self._keysym_ok is not False:
            try:
                syms = [named_keysym(p) for p in parts]
                if all(s is not None for s in syms):
                    for s in syms: self.keysym(s, True)
                    if is_human():
                        sleep_s(0.03)
                    for s in reversed(syms): self.keysym(s, False)
                    self._keysym_ok = True
                    return
            except GLib.GError:
                self._keysym_ok = False
        codes = [KEYCODES.get(p if len(p) > 1 else p.lower()) for p in parts]
        codes = [c for c in codes if c]
        for c in codes: self.keycode(c, True)
        if is_human():
            sleep_s(0.03)
        for c in reversed(codes): self.keycode(c, False)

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
    if tok != sock_token:
        return None, 'auth'
    return body, None

# Input verbs blocked after emergency kill (observe still allowed).
_MUTATION_VERBS = frozenset({
    'move', 'moverel', 'click', 'type', 'key', 'scroll', 'drag',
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


def dispatch(r, argv):
    """Execute one input verb against an already-started session."""
    verb = argv[0]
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
        try:
            from hud_overlay import trigger_kill
            return {'ok': True, **trigger_kill(reason)}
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
        for i in range(1, 11):
            r.move(round(int(x1)+(int(x2)-int(x1))*i/10), round(int(y1)+(int(y2)-int(y1))*i/10))
        r.button('left', False)
    elif verb == 'cursorpos':
        return {'x': r.last_pos[0], 'y': r.last_pos[1]}
    elif verb == 'frame_meta':
        if r.frames is None:
            return {'hasFrame': False, 'running': False, 'source': None,
                    'error': 'frame_buffer_unavailable'}
        return r.frames.meta()
    elif verb == 'frame':
        # ["frame", "/abs/or/rel/out.png"] — copy latest PipeWire frame to disk.
        if r.frames is None:
            return {'ok': False, 'error': 'frame_buffer_unavailable'}
        path = argv[1] if len(argv) > 1 else os.path.join(state_dir(), 'frame.png')
        return r.frames.save_png(path)
    elif verb == 'status':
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
        return {'alive': r.alive, 'stream': r.stream and r.stream[0],
                'cursor': list(r.last_pos), 'session': bool(r.session),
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

    r = Remote()
    r.start()                                   # single consent dialog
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
    # A RemoteDesktop session can't be silently restored — each daemon needs a
    # FRESH interactive Start that the user approves (grants devices + a
    # screen-cast stream). If the dialog wasn't approved we get a hollow session:
    # stream=None and every Notify* call fails "not allowed". Detect that up front
    # so we don't advertise READY on a dead session.
    if r.stream is None:
        sys.stderr.write('HOLLOW_SESSION: no screen-cast stream — the consent '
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

    # Emergency-stop: global keyboard chord (primary) + optional HUD banner.
    # COMPUTERCTRL_HUD=0 disables banner; hotkey listener still starts unless
    # COMPUTERCTRL_HOTKEY=0.
    hud_proc = None
    hotkey_threads = []
    want_hud = os.environ.get('COMPUTERCTRL_HUD', '1').strip().lower() not in (
        '0', 'false', 'no', 'off',
    )
    want_hotkey = os.environ.get('COMPUTERCTRL_HOTKEY', '1').strip().lower() not in (
        '0', 'false', 'no', 'off',
    )
    if want_hotkey:
        try:
            from kill_hotkey import start_listeners, chord_label

            def _on_kill():
                r.killed = True
                try:
                    from hud_overlay import trigger_kill
                    trigger_kill('hotkey')
                except Exception:
                    pass
                sys.stderr.write('EMERGENCY STOP: kill hotkey latched — input blocked\n')

            hot = start_listeners(on_kill=_on_kill)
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
                hud_proc = subprocess.Popen(
                    [sys.executable, '-u', hud_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
                sys.stderr.write(f'hud: started pid={hud_proc.pid}\n')
        except Exception as e:
            sys.stderr.write(f'hud: start failed: {e}\n')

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

    # Clear kill latch for a fresh authorize unless sticky kill requested.
    if os.environ.get('COMPUTERCTRL_HUD_KEEP_KILL', '').strip() not in ('1', 'true', 'yes'):
        try:
            kp = _kill_file_path()
            if os.path.exists(kp):
                os.unlink(kp)
        except Exception:
            pass
    r.killed = False

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    try: os.chmod(SOCK, 0o600)                       # this Unix user only
    except Exception: pass
    srv.listen(8)
    srv.settimeout(25)                              # keep-alive tick when idle
    sys.stderr.write(f'stream={r.stream and r.stream[0]} session={sid}\n')
    print('DAEMON_READY', flush=True)
    while True:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            # No commands for a while — nudge the session (no-op relative move)
            # so the compositor doesn't reap it for inactivity. Stays warm for
            # the agent to drive on demand.
            if kill_latched():
                r.killed = True
            if not r.killed:
                try: r.moverel(0, 0)
                except Exception: pass
            continue
        try:
            raw = conn.recv(1 << 16).decode()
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
            result = dispatch(r, json.loads(body))
            conn.sendall(('ok ' + json.dumps(result)).encode() if result is not None else b'ok\n')
        except Exception as e:
            conn.sendall(('err ' + str(e)).encode())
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
    r = Remote()
    r.start()                        # one-shot: consent dialog per invocation
    dispatch(r, argv)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
