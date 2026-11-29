#!/usr/bin/env python3
"""Global emergency-stop hotkey listener (OS-aware, keyboard-first).

Default chord: Ctrl+Shift+Alt+C (Linux/Windows), ⌘⇧⌥C (macOS).

Linux strategy (in order):
  1. X11 GrabKey via libX11 (works on X11 and typically on GNOME Xwayland)
  2. xdg-desktop-portal GlobalShortcuts (native Wayland when supported)

When the chord fires, calls hud_overlay.trigger_kill() so the daemon blocks input.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable


def platform_key() -> str:
    if sys.platform == 'darwin':
        return 'macos'
    if sys.platform.startswith('win'):
        return 'windows'
    return 'linux'


def chord_label(plat: str | None = None) -> str:
    p = plat or platform_key()
    override = os.environ.get('COMPUTERCTRL_KILL_CHORD')
    if override:
        return override
    if p == 'macos':
        return '⌘⇧⌥C'
    return 'Ctrl+Shift+Alt+C'


def _fire_kill(reason: str = 'hotkey') -> None:
    try:
        # Prefer shared latch helper
        from hud_overlay import trigger_kill
        trigger_kill(reason)
    except Exception:
        # Minimal latch without full HUD import
        import json
        rt = os.environ.get('XDG_RUNTIME_DIR')
        path = os.environ.get('COMPUTERCTRL_KILL_PATH')
        if not path:
            base = os.path.join(rt, 'computerctrl') if rt else os.path.expanduser(
                '~/.local/state/computerctrl'
            )
            os.makedirs(base, mode=0o700, exist_ok=True)
            path = os.path.join(base, 'kill')
        payload = {
            'killed': True,
            'reason': reason,
            'at': int(time.time() * 1000),
            'pid': os.getpid(),
            'platform': platform_key(),
        }
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(payload, f)
        os.replace(tmp, path)


# ---------------------------------------------------------------------------
# X11 / Xwayland global grab (ctypes — no python-xlib dependency)
# ---------------------------------------------------------------------------

def start_x11_grab(on_kill: Callable[[], None] | None = None) -> threading.Thread | None:
    """Grab Ctrl+Shift+Alt+C on the X root window. Returns thread or None."""
    display_name = os.environ.get('DISPLAY')
    if not display_name:
        return None
    try:
        import ctypes
        import ctypes.util
    except Exception:
        return None

    libname = ctypes.util.find_library('X11')
    if not libname:
        return None
    try:
        x11 = ctypes.cdll.LoadLibrary(libname)
    except OSError:
        return None

    # Types
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_uint
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XGrabKey.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ]
    x11.XGrabKey.restype = ctypes.c_int
    x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    x11.XNextEvent.restype = ctypes.c_int
    x11.XPending.argtypes = [ctypes.c_void_p]
    x11.XPending.restype = ctypes.c_int
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int

    ControlMask = 1 << 2
    ShiftMask = 1 << 0
    Mod1Mask = 1 << 3   # Alt
    LockMask = 1 << 1
    Mod2Mask = 1 << 4   # NumLock
    GrabModeAsync = 1
    KeyPress = 2

    class XEvent(ctypes.Structure):
        _fields_ = [('data', ctypes.c_byte * 192)]

    class XKeyEvent(ctypes.Structure):
        _fields_ = [
            ('type', ctypes.c_int),
            ('serial', ctypes.c_ulong),
            ('send_event', ctypes.c_int),
            ('display', ctypes.c_void_p),
            ('window', ctypes.c_ulong),
            ('root', ctypes.c_ulong),
            ('subwindow', ctypes.c_ulong),
            ('time', ctypes.c_ulong),
            ('x', ctypes.c_int),
            ('y', ctypes.c_int),
            ('x_root', ctypes.c_int),
            ('y_root', ctypes.c_int),
            ('state', ctypes.c_uint),
            ('keycode', ctypes.c_uint),
            ('same_screen', ctypes.c_int),
        ]

    dpy = x11.XOpenDisplay(display_name.encode())
    if not dpy:
        return None
    root = x11.XDefaultRootWindow(dpy)
    keysym = x11.XStringToKeysym(b'c')
    if not keysym:
        keysym = 0x0063  # XK_c
    keycode = x11.XKeysymToKeycode(dpy, keysym)
    if not keycode:
        x11.XCloseDisplay(dpy)
        return None

    modifiers = ControlMask | ShiftMask | Mod1Mask
    # Grab with/without Capslock and NumLock so the chord always works
    for extra in (0, LockMask, Mod2Mask, LockMask | Mod2Mask):
        x11.XGrabKey(
            dpy, keycode, modifiers | extra, root,
            True, GrabModeAsync, GrabModeAsync,
        )

    stop = threading.Event()
    cb = on_kill or (lambda: _fire_kill('hotkey-x11'))

    def loop():
        ev = XEvent()
        try:
            while not stop.is_set():
                # Avoid hard-blocking forever so we can exit
                if x11.XPending(dpy) == 0:
                    time.sleep(0.05)
                    continue
                x11.XNextEvent(dpy, ctypes.byref(ev))
                kev = ctypes.cast(ctypes.byref(ev), ctypes.POINTER(XKeyEvent)).contents
                if kev.type != KeyPress:
                    continue
                state = kev.state & (ControlMask | ShiftMask | Mod1Mask | LockMask | Mod2Mask)
                need = ControlMask | ShiftMask | Mod1Mask
                # Ignore lock bits when comparing
                core = state & (ControlMask | ShiftMask | Mod1Mask)
                if kev.keycode == keycode and core == need:
                    try:
                        cb()
                    except Exception:
                        pass
        finally:
            try:
                x11.XCloseDisplay(dpy)
            except Exception:
                pass

    t = threading.Thread(target=loop, name='cctrl-kill-x11', daemon=True)
    t.stop_event = stop  # type: ignore[attr-defined]
    t.start()
    return t


# ---------------------------------------------------------------------------
# Portal GlobalShortcuts (native Wayland path)
# ---------------------------------------------------------------------------

def start_portal_global_shortcut(on_kill: Callable[[], None] | None = None, readiness=None) -> threading.Thread | None:
    """Bind Ctrl+Shift+Alt+C via xdg-desktop-portal GlobalShortcuts."""
    try:
        import gi
        from gi.repository import Gio, GLib
    except Exception:
        return None

    cb = on_kill or (lambda: _fire_kill('hotkey-portal'))
    stop = threading.Event()

    def loop():
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception:
            if readiness: readiness(False)
            return

        main = GLib.MainLoop()
        session_handle = {}
        token_base = f'cctrl{os.getpid()}'

        def request(iface: str, method: str, params_builder, token: str, timeout_s: int = 30):
            result = {}
            sender = bus.get_unique_name().lstrip(':').replace('.', '_')
            req_path = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'

            def on_resp(_c, _s, _p, _i, _sig, parameters):
                if _p != req_path and not _p.endswith('/' + token):
                    return
                code, res = parameters.unpack()
                result['code'] = code
                result['res'] = res
                main.quit()

            sub = bus.signal_subscribe(
                'org.freedesktop.portal.Desktop',
                'org.freedesktop.portal.Request',
                'Response',
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                on_resp,
            )
            timer = None
            try:
                bus.call_sync(
                    'org.freedesktop.portal.Desktop',
                    '/org/freedesktop/portal/desktop',
                    iface,
                    method,
                    params_builder(token),
                    None,
                    Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                )
                ctx = GLib.MainContext.default()
                while ctx.pending(): ctx.iteration(False)
                if 'code' not in result:
                    def timeout():
                        result['timeout'] = True
                        main.quit()
                        return False
                    timer = GLib.timeout_add_seconds(timeout_s, timeout)
                    main.run()
            finally:
                if timer is not None and not result.get('timeout'):
                    GLib.source_remove(timer)
                try:
                    bus.signal_unsubscribe(sub)
                except Exception:
                    pass
            return result

        GS = 'org.freedesktop.portal.GlobalShortcuts'
        try:
            # Host apps must present an app id on some portal builds.
            try:
                GLib.set_prgname('computerctrl')
                GLib.set_application_name('ComputerCTRL')
            except Exception:
                pass
            # CreateSession
            sess_tok = f'{token_base}sess'
            req_tok = f'{token_base}cs'
            r = request(
                GS,
                'CreateSession',
                lambda t: GLib.Variant('(a{sv})', ({
                    'handle_token': GLib.Variant('s', t),
                    'session_handle_token': GLib.Variant('s', sess_tok),
                    'app_id': GLib.Variant('s', 'org.computerctrl.daemon'),
                },)),
                req_tok,
            )
            if r.get('code') != 0 or not r.get('res'):
                if readiness: readiness(False)
                return
            session = r['res'].get('session_handle')
            if not session:
                sender = bus.get_unique_name().lstrip(':').replace('.', '_')
                session = f'/org/freedesktop/portal/desktop/session/{sender}/{sess_tok}'
            session_handle['path'] = session

            shortcuts = [
                (
                    'computerctrl.kill',
                    {
                        'description': GLib.Variant(
                            's', 'Emergency stop ComputerCTRL agent input'
                        ),
                        'preferred_trigger': GLib.Variant('s', 'CTRL+SHIFT+ALT+C'),
                    },
                ),
            ]
            bind_tok = f'{token_base}bind'
            bound = request(
                GS,
                'BindShortcuts',
                lambda t: GLib.Variant(
                    '(oa(sa{sv})sa{sv})',
                    (
                        session,
                        shortcuts,
                        '',
                        {'handle_token': GLib.Variant('s', t)},
                    ),
                ),
                bind_tok,
                timeout_s=120,
            )
            if bound.get('code') != 0:
                if readiness: readiness(False)
                return
            if readiness: readiness(True)

            def on_activated(_c, _s, _p, _i, _sig, parameters):
                _sess, shortcut_id, _ts, _opts = parameters.unpack()
                if shortcut_id == 'computerctrl.kill':
                    try:
                        cb()
                    except Exception:
                        pass

            bus.signal_subscribe(
                'org.freedesktop.portal.Desktop',
                GS,
                'Activated',
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                on_activated,
            )

            def check_stop():
                if stop.is_set():
                    main.quit()
                    return False
                return True

            GLib.timeout_add_seconds(1, check_stop)
            main.run()
        except Exception:
            # Portal path is optional; X11 grab is the common success case.
            if readiness: readiness(False)
            return

    t = threading.Thread(target=loop, name='cctrl-kill-portal', daemon=True)
    t.stop_event = stop  # type: ignore[attr-defined]
    t.start()
    return t


def start_listeners(on_kill: Callable[[], None] | None = None) -> dict:
    """Start all available global hotkey backends. Returns status dict."""
    status = {'platform': platform_key(), 'chord': chord_label(), 'backends': []}
    if platform_key() == 'linux':
        wayland = bool(os.environ.get('WAYLAND_DISPLAY'))
        status['nativeWayland'] = 'pending' if wayland else 'not-applicable'
        if wayland:
            status['warning'] = ('Xwayland grabs do not cover native Wayland windows. '
                'Until GlobalShortcuts is bound, use the tray/HUD stop or configure a compositor binding to computerctrl-hud kill.')
            sys.stderr.write('hotkey: ' + status['warning'] + '\n')
        def readiness(bound):
            status['nativeWayland'] = 'bound' if bound else 'unavailable'
            if bound and wayland: status['warning'] = None
            elif wayland: sys.stderr.write('hotkey: native GlobalShortcuts unavailable; compositor binding or tray/HUD stop required\n')
        t1 = start_x11_grab(on_kill)
        if t1:
            status['backends'].append('x11-grab')
        t2 = start_portal_global_shortcut(on_kill, readiness=readiness)
        if t2:
            status['backends'].append('portal-global-shortcuts')
        elif wayland:
            readiness(False)
    elif platform_key() == 'macos':
        status['backends'].append('stub-macos')  # future: CGEventTap
    elif platform_key() == 'windows':
        status['backends'].append('stub-windows')  # future: RegisterHotKey
    return status


if __name__ == '__main__':
    print(json_dumps := __import__('json').dumps(start_listeners()))
    print('Listening for', chord_label(), '— Ctrl+C to exit', flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
