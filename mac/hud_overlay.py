#!/usr/bin/env python3
"""ComputerCTRL emergency-stop HUD (Linux and macOS; Windows stub).

Keyboard-first kill switch. Default chord (OS-aware):
  Linux / Windows: Ctrl+Shift+Alt+C
  macOS:           ⌘⇧⌥C

Global listeners (see kill_hotkey.py):
  - X11 GrabKey (works on X11 and usually GNOME Xwayland)
  - xdg-desktop-portal GlobalShortcuts when the compositor supports it

Small always-on-top banner (top-center) only *reminds* the user of the chord
and flees when the pointer enters it. Optional tiny STOP is secondary.

Capture hygiene (Wayland has no portable "never capture this window"):
  - Title markers match host-exclusion filters
  - Geometry in $XDG_RUNTIME_DIR/computerctrl/hud.json for stream-frame masking
  - Kill latch: $XDG_RUNTIME_DIR/computerctrl/kill (+ daemon ["kill"] notify)

CLI: python3 hud_overlay.py kill|status|clear|listen
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time


def runtime_dir() -> str:
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR')
    if xdg_rt:
        return os.path.join(xdg_rt, 'computerctrl')
    override = os.environ.get('COMPUTERCTRL_STATE_DIR')
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return os.path.join(xdg, 'computerctrl')
    if sys.platform == 'darwin':
        return os.path.join(
            os.path.expanduser('~/Library/Application Support'), 'computerctrl'
        )
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')


def state_dir() -> str:
    override = os.environ.get('COMPUTERCTRL_STATE_DIR')
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return os.path.join(xdg, 'computerctrl')
    if sys.platform == 'darwin':
        return os.path.join(
            os.path.expanduser('~/Library/Application Support'), 'computerctrl'
        )
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')


def ensure_dir(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, mode=mode, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def kill_path() -> str:
    env = os.environ.get('COMPUTERCTRL_KILL_PATH')
    if env:
        return os.path.expanduser(env)
    return os.path.join(runtime_dir(), 'kill')


def hud_geom_path() -> str:
    return os.path.join(runtime_dir(), 'hud.json')


def platform_key() -> str:
    if sys.platform == 'darwin':
        return 'macos'
    if sys.platform.startswith('win'):
        return 'windows'
    return 'linux'


def kill_chord_label(plat: str | None = None) -> str:
    p = plat or platform_key()
    override = os.environ.get('COMPUTERCTRL_KILL_CHORD')
    if override:
        return override
    if p == 'macos':
        return '⌘⇧⌥C'
    # Linux + Windows default (avoids Ctrl+Shift+Esc = Task Manager on Windows)
    return 'Ctrl+Shift+Alt+C'


def trigger_kill(reason: str = 'user') -> dict:
    """Latch kill file and notify daemon if running. Idempotent."""
    ensure_dir(runtime_dir())
    payload = {
        'killed': True,
        'reason': reason,
        'at': int(time.time() * 1000),
        'pid': os.getpid(),
        'platform': platform_key(),
    }
    path = kill_path()
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(payload, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

    sock = os.environ.get('COMPUTERCTRL_WL_SOCK') or os.path.join(runtime_dir(), 'wayland.sock')
    tok = ''
    for tp in (
        os.path.join(state_dir(), 'sock_token'),
        os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl', 'sock_token'),
    ):
        try:
            tok = open(tp).read().strip()
            if tok:
                break
        except Exception:
            continue
    if tok and os.path.exists(sock):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(sock)
            s.sendall((tok + '\n' + json.dumps(['kill', reason])).encode())
            s.recv(4096)
            s.close()
        except Exception:
            pass
    return payload


def clear_kill() -> None:
    try:
        os.unlink(kill_path())
    except OSError:
        pass
    try:
        os.unlink(hud_geom_path())
    except OSError:
        pass


def is_killed() -> bool:
    try:
        with open(kill_path()) as f:
            data = json.load(f)
        return bool(data.get('killed'))
    except Exception:
        return False


def publish_geom(x: int, y: int, w: int, h: int) -> None:
    ensure_dir(runtime_dir())
    payload = {
        'x': int(x), 'y': int(y), 'w': int(w), 'h': int(h),
        'title': 'ComputerCTRL HUD',
        'excludeFromCapture': True,
        'updatedAt': int(time.time() * 1000),
    }
    path = hud_geom_path()
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(payload, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Tk HUD (uses Xwayland on GNOME; AppKit-backed Tk on macOS)
# ---------------------------------------------------------------------------

def run_tk_hud(plat: str = 'linux') -> int:
    try:
        import tkinter as tk
        from tkinter import font as tkfont
    except Exception as e:
        sys.stderr.write(f'tkinter unavailable for HUD: {e}\n')
        return 2

    chord = kill_chord_label(plat)
    ensure_dir(runtime_dir())
    # Fresh authorize session: clear prior kill when HUD starts unless sticky
    if os.environ.get('COMPUTERCTRL_HUD_KEEP_KILL', '').strip() not in ('1', 'true', 'yes'):
        clear_kill()

    root = tk.Tk()
    root.title('ComputerCTRL HUD · computerctrl · computer-use')
    root.overrideredirect(True)
    try:
        root.attributes('-topmost', True)
    except Exception:
        pass
    try:
        root.attributes('-alpha', 0.92)
    except Exception:
        pass

    bg = '#141820'
    fg = '#e8eaed'
    frm = tk.Frame(root, bg=bg, bd=1, relief='solid', highlightthickness=0)
    frm.pack(fill='both', expand=True)

    fnt = tkfont.Font(family='Cantarell', size=10)
    fnt_b = tkfont.Font(family='Cantarell', size=10, weight='bold')
    lbl = tk.Label(
        frm,
        text=f'ComputerCTRL active · press {chord} to stop',
        bg=bg, fg=fg, font=fnt, padx=10, pady=6,
    )
    lbl.pack(side='left')
    # Small secondary control (keyboard is primary — clicks often miss overlays)
    stop = tk.Button(
        frm, text='STOP', bg='#8b1e1e', fg='#ffcdd2', activebackground='#c62828',
        activeforeground='white', font=fnt_b, relief='flat', padx=8, pady=2,
        cursor='hand2',
    )
    stop.pack(side='right', padx=6, pady=4)

    # Measure
    root.update_idletasks()
    ww = max(root.winfo_reqwidth(), 380)
    hh = max(root.winfo_reqheight(), 40)

    # Primary monitor size (tk)
    mon_w = root.winfo_screenwidth()
    mon_h = root.winfo_screenheight()
    # Corner slots: 0 top-center, 1 top-right, 2 bot-right, 3 bot-left, 4 top-left
    corner_i = [0]
    margin = 12

    def slot_xy(slot: int) -> tuple[int, int]:
        if slot == 0:
            return (mon_w - ww) // 2, margin
        if slot == 1:
            return mon_w - ww - margin, margin
        if slot == 2:
            return mon_w - ww - margin, mon_h - hh - margin
        if slot == 3:
            return margin, mon_h - hh - margin
        return margin, margin

    anim = {'x': 0, 'y': 0, 'tx': 0, 'ty': 0, 'busy': False}

    def apply_pos(x: int, y: int):
        anim['x'], anim['y'] = x, y
        root.geometry(f'{ww}x{hh}+{x}+{y}')
        publish_geom(x, y, ww, hh)

    def animate_step():
        if not anim['busy']:
            return
        x, y = anim['x'], anim['y']
        tx, ty = anim['tx'], anim['ty']
        nx = x + int((tx - x) * 0.28)
        ny = y + int((ty - y) * 0.28)
        if abs(tx - nx) < 2 and abs(ty - ny) < 2:
            nx, ny = tx, ty
            anim['busy'] = False
        apply_pos(nx, ny)
        if anim['busy']:
            root.after(16, animate_step)

    def go_slot(slot: int, smooth: bool = True):
        tx, ty = slot_xy(slot)
        corner_i[0] = slot
        if not smooth:
            apply_pos(tx, ty)
            return
        anim['tx'], anim['ty'] = tx, ty
        if not anim['busy']:
            anim['busy'] = True
            animate_step()

    def on_enter(_evt=None):
        # Flee to next corner when the pointer enters the banner
        go_slot((corner_i[0] + 1) % 5, smooth=True)

    def do_stop(reason: str = 'hotkey'):
        trigger_kill(reason)
        lbl.config(text=f'STOPPED ({chord}) — agent input blocked')
        stop.config(state='disabled')
        # Keep banner visible briefly so the user sees the latch took effect
        root.after(2800, root.destroy)

    stop.config(command=lambda: do_stop('hud-button'))
    for w in (root, frm, lbl, stop):
        w.bind('<Enter>', on_enter)

    # Global keyboard kill (primary). Skip if parent daemon already owns the grab.
    if os.environ.get('COMPUTERCTRL_HOTKEY', '1').strip().lower() not in (
        '0', 'false', 'no', 'off',
    ):
        try:
            from kill_hotkey import start_listeners, chord_label
            hot = start_listeners(on_kill=lambda: root.after(0, lambda: do_stop('hotkey')))
            backends = ','.join(hot.get('backends') or []) or 'none'
            sys.stderr.write(f'hud hotkey: {chord_label()} via [{backends}]\n')
            if not hot.get('backends'):
                lbl.config(
                    text=f'ComputerCTRL · press {chord} '
                    f'(global grab unavailable — run: python3 hud_overlay.py kill)'
                )
        except Exception as e:
            sys.stderr.write(f'hud hotkey start failed: {e}\n')
    else:
        sys.stderr.write('hud: global hotkey owned by daemon; banner is reminder only\n')

    go_slot(0, smooth=False)

    def tick():
        if is_killed():
            lbl.config(text=f'STOPPED ({chord}) — agent input blocked')
            stop.config(state='disabled')
        publish_geom(anim['x'], anim['y'], ww, hh)
        root.after(400, tick)

    root.after(400, tick)

    def topmost():
        try:
            root.attributes('-topmost', True)
        except Exception:
            pass
        root.after(2000, topmost)

    root.after(2000, topmost)
    root.mainloop()
    return 0


def run_linux_hud() -> int:
    return run_tk_hud('linux')


def run_macos_hud() -> int:
    return run_tk_hud('macos')


def run_windows_hud() -> int:
    sys.stderr.write(
        'Windows HUD not built yet. Chord will be '
        f'{kill_chord_label("windows")}. Use: python3 hud_overlay.py kill\n'
    )
    return 2


def main(argv=None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    if argv and argv[0] in ('kill', '--kill'):
        print(json.dumps(trigger_kill('cli')))
        return 0
    if argv and argv[0] in ('status', '--status'):
        print(json.dumps({
            'killed': is_killed(),
            'killPath': kill_path(),
            'hudGeom': hud_geom_path(),
            'chord': kill_chord_label(),
            'platform': platform_key(),
        }))
        return 0
    if argv and argv[0] in ('clear', '--clear'):
        clear_kill()
        print(json.dumps({'cleared': True}))
        return 0
    if argv and argv[0] in ('listen', '--listen'):
        # Headless global hotkey only (no banner)
        from kill_hotkey import start_listeners, chord_label
        st = start_listeners()
        print(json.dumps(st))
        sys.stderr.write(f'Listening for {chord_label()} — Ctrl+C to exit\n')
        try:
            while True:
                time.sleep(1)
                if is_killed():
                    sys.stderr.write('Kill latched — exiting listener\n')
                    return 0
        except KeyboardInterrupt:
            return 0

    plat = platform_key()
    if plat == 'linux':
        return run_linux_hud()
    if plat == 'macos':
        return run_macos_hud()
    if plat == 'windows':
        return run_windows_hud()
    sys.stderr.write(f'unsupported platform {plat}\n')
    return 2


if __name__ == '__main__':
    sys.exit(main())
