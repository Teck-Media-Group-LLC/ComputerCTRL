#!/usr/bin/env python3
"""Global emergency-stop hotkey listener (OS-aware, keyboard-first).

Default chord: Ctrl+Shift+Alt+C (Linux/Windows), ⌘⇧⌥C (macOS).

Linux strategy (in order):
  1. X11 GrabKey via libX11 (works on X11 and typically on GNOME Xwayland)
  2. xdg-desktop-portal GlobalShortcuts (native Wayland when supported)

macOS strategy: a listen-only Quartz CGEventTap for Command+Shift+Option+C.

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
            if rt:
                base = os.path.join(rt, 'computerctrl')
            elif sys.platform == 'darwin':
                base = os.path.expanduser('~/Library/Application Support/computerctrl')
            else:
                base = os.path.expanduser('~/.local/state/computerctrl')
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

def start_portal_global_shortcut(on_kill: Callable[[], None] | None = None) -> threading.Thread | None:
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
            return

        main = GLib.MainLoop()
        session_handle = {}
        token_base = f'cctrl{os.getpid()}'

        def request(iface: str, method: str, params_builder, token: str, timeout_s: int = 30):
            result = {}
            sender = bus.get_unique_name().lstrip(':').replace('.', '_')
            req_path = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'

            def on_resp(_c, _s, _p, _i, _sig, parameters):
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
                GLib.timeout_add_seconds(timeout_s, main.quit)
                main.run()
            finally:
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
            request(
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
            return

    t = threading.Thread(target=loop, name='cctrl-kill-portal', daemon=True)
    t.stop_event = stop  # type: ignore[attr-defined]
    t.start()
    return t


# ---------------------------------------------------------------------------
# macOS Quartz global event tap
# ---------------------------------------------------------------------------

def start_macos_event_tap(on_kill: Callable[[], None] | None = None) -> threading.Thread | None:
    """Listen for Command+Shift+Option+C through a passive CGEventTap."""
    if sys.platform != 'darwin':
        return None
    try:
        import ctypes
    except Exception:
        return None

    try:
        cg = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
        cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    except OSError:
        return None

    # Quartz constants (stable public CoreGraphics API values).
    kCGHIDEventTap = 0
    kCGHeadInsertEventTap = 0
    kCGEventTapOptionListenOnly = 1
    kCGEventKeyDown = 10
    kCGKeyboardEventKeycode = 9
    kCGEventFlagMaskShift = 1 << 17
    kCGEventFlagMaskAlternate = 1 << 19
    kCGEventFlagMaskCommand = 1 << 20
    c_keycode = 8

    CALLBACK = ctypes.CFUNCTYPE(
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    cg.CGEventTapCreate.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint64,
        CALLBACK, ctypes.c_void_p,
    ]
    cg.CGEventTapCreate.restype = ctypes.c_void_p
    cg.CGEventGetFlags.argtypes = [ctypes.c_void_p]
    cg.CGEventGetFlags.restype = ctypes.c_uint64
    cg.CGEventGetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    cg.CGEventGetIntegerValueField.restype = ctypes.c_int64
    cg.CGEventTapEnable.argtypes = [ctypes.c_void_p, ctypes.c_bool]
    cf.CFMachPortCreateRunLoopSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
    cf.CFMachPortCreateRunLoopSource.restype = ctypes.c_void_p
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_ubyte]
    cf.CFRunLoopRunInMode.restype = ctypes.c_int32
    cf.CFRelease.argtypes = [ctypes.c_void_p]

    cb = on_kill or (lambda: _fire_kill('hotkey-macos'))
    need = kCGEventFlagMaskShift | kCGEventFlagMaskAlternate | kCGEventFlagMaskCommand

    @CALLBACK
    def event_callback(_proxy, event_type, event, _refcon):
        if event_type == kCGEventKeyDown and event:
            flags = cg.CGEventGetFlags(event)
            keycode = cg.CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
            if keycode == c_keycode and flags & need == need:
                try:
                    cb()
                except Exception:
                    pass
        return event

    tap = cg.CGEventTapCreate(
        kCGHIDEventTap,
        kCGHeadInsertEventTap,
        kCGEventTapOptionListenOnly,
        1 << kCGEventKeyDown,
        event_callback,
        None,
    )
    if not tap:
        return None
    source = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
    if not source:
        cf.CFRelease(tap)
        return None
    common_modes = ctypes.c_void_p.in_dll(cf, 'kCFRunLoopCommonModes').value
    stop = threading.Event()

    def loop():
        try:
            run_loop = cf.CFRunLoopGetCurrent()
            cf.CFRunLoopAddSource(run_loop, source, common_modes)
            cg.CGEventTapEnable(tap, True)
            while not stop.is_set():
                cf.CFRunLoopRunInMode(common_modes, 0.25, True)
        finally:
            try:
                cf.CFRelease(source)
                cf.CFRelease(tap)
            except Exception:
                pass

    t = threading.Thread(target=loop, name='cctrl-kill-macos', daemon=True)
    t.stop_event = stop  # type: ignore[attr-defined]
    # Keep the ctypes callback alive for the lifetime of the tap.
    t.event_callback = event_callback  # type: ignore[attr-defined]
    t.start()
    return t


def start_listeners(on_kill: Callable[[], None] | None = None) -> dict:
    """Start all available global hotkey backends. Returns status dict."""
    status = {'platform': platform_key(), 'chord': chord_label(), 'backends': []}
    if platform_key() == 'linux':
        t1 = start_x11_grab(on_kill)
        if t1:
            status['backends'].append('x11-grab')
        t2 = start_portal_global_shortcut(on_kill)
        if t2:
            status['backends'].append('portal-global-shortcuts')
    elif platform_key() == 'macos':
        t = start_macos_event_tap(on_kill)
        if t:
            status['backends'].append('quartz-event-tap')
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
