#!/usr/bin/env python3
"""Click-through perimeter gradient glow indicating active desktop agent control.

Renders a soft spectrum light band around the display edges (inspired by calm
warm-neutral spectrum tokens) that blooms when an agent claims control, drifts
around the screen while active, breathes honey when awaiting app approval, and
fades out cleanly when idle.

Uses an override-redirect RGBA window with an empty Cairo input region so 100%
of pointer and keyboard events pass through undisturbed.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time

_HERE = os.path.dirname(os.path.realpath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import settings_store

# 8-stop warm-neutral spectrum palette (RGB 0..1):
# teal, sea, mist, blue, lilac, honey, clay, terracotta
SPECTRUM_STOPS: tuple[tuple[float, float, float], ...] = (
    (0x2F / 255.0, 0x80 / 255.0, 0x79 / 255.0),
    (0x4D / 255.0, 0x9A / 255.0, 0x92 / 255.0),
    (0x7F / 255.0, 0xB3 / 255.0, 0xAE / 255.0),
    (0x8F / 255.0, 0xA9 / 255.0, 0xC6 / 255.0),
    (0xA9 / 255.0, 0xA2 / 255.0, 0xB8 / 255.0),
    (0xC8 / 255.0, 0xA4 / 255.0, 0x73 / 255.0),
    (0xB8 / 255.0, 0x78 / 255.0, 0x5E / 255.0),
    (0xA3 / 255.0, 0x55 / 255.0, 0x48 / 255.0),
)

LOOP_STOPS = 16


def lerp_rgb(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    t: float,
) -> tuple[float, float, float]:
    t = max(0.0, min(1.0, t))
    return (
        a[0] + (b[0] - a[0]) * t,
        a[1] + (b[1] - a[1]) * t,
        a[2] + (b[2] - a[2]) * t,
    )


def lighten_rgb(c: tuple[float, float, float], amount: float) -> tuple[float, float, float]:
    return lerp_rgb(c, (1.0, 1.0, 1.0), amount)


def build_seamless_loop(
    colors: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    count: int = LOOP_STOPS,
) -> list[tuple[float, float, float]]:
    """Mirror colors out and back and resample to `count` stops so rotation is seamless."""
    if not colors:
        return [(0.18, 0.5, 0.47)] * count
    if len(colors) == 1:
        return [colors[0]] * count
    closed = list(colors) + list(reversed(colors))[1:]
    span = len(closed) - 1
    out: list[tuple[float, float, float]] = []
    for idx in range(count):
        pos = (idx / float(count)) * span
        lo = min(int(pos), span - 1)
        out.append(lerp_rgb(closed[lo], closed[lo + 1], pos - lo))
    return out


def sample_loop(loop: list[tuple[float, float, float]], frac: float) -> tuple[float, float, float]:
    """Sample a seamless color loop at normalized position `frac` in [0, 1)."""
    n = len(loop)
    pos = (frac % 1.0) * n
    i0 = int(pos) % n
    i1 = (i0 + 1) % n
    return lerp_rgb(loop[i0], loop[i1], pos - int(pos))


PALETTE_FULL = build_seamless_loop(SPECTRUM_STOPS)
PALETTE_COOL = build_seamless_loop(SPECTRUM_STOPS[:4])
PALETTE_WAITING = build_seamless_loop([
    SPECTRUM_STOPS[5],
    lighten_rgb(SPECTRUM_STOPS[5], 0.30),
    SPECTRUM_STOPS[5],
    SPECTRUM_STOPS[6],
])
PALETTE_ALERT = build_seamless_loop([SPECTRUM_STOPS[6], SPECTRUM_STOPS[7]])


PHASE_SPECS = {
    'idle': {
        'colors': PALETTE_FULL,
        'rotation_s': 0.0,
        'breath_s': 0.0,
        'intensity': 0.0,
        'reach_px': 18.0,
    },
    'ready': {
        'colors': PALETTE_COOL,
        'rotation_s': 14.0,
        'breath_s': 0.0,
        'intensity': 0.55,
        'reach_px': 15.0,
    },
    'acting': {
        'colors': PALETTE_FULL,
        'rotation_s': 6.0,
        'breath_s': 0.0,
        'intensity': 0.92,
        'reach_px': 22.0,
    },
    'approval': {
        'colors': PALETTE_WAITING,
        'rotation_s': 14.0,
        'breath_s': 2.4,
        'intensity': 0.95,
        'reach_px': 24.0,
    },
    'stopped': {
        'colors': PALETTE_ALERT,
        'rotation_s': 0.0,
        'breath_s': 0.0,
        'intensity': 0.95,
        'reach_px': 20.0,
    },
}


def resolve_phase(status: dict, cfg: dict, *, pending_count: int = 0) -> tuple[str, bool]:
    """Determine (phase_name, reduced_motion) from daemon status and saved settings."""
    mode = str(cfg.get('screenGlow', 'active')).strip().lower()
    if mode == 'off':
        return 'idle', True
    reduced = mode == 'static'
    if not status or not status.get('daemonAlive'):
        return 'idle', reduced
    if status.get('killed'):
        return 'stopped', True
    if pending_count > 0:
        return 'approval', reduced
    owner = (status.get('control') or {}).get('owner')
    if owner:
        return 'acting', reduced
    if mode == 'always' and status.get('inputAuthorised'):
        return 'ready', reduced
    return 'idle', reduced


def _probe_daemon(timeout: float = 0.5) -> dict:
    from wayland_input import SOCK, STATE_DIR
    try:
        token = Path(STATE_DIR, 'sock_token').read_text(encoding='utf-8').strip()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(SOCK)
            client.sendall((token + '\n["status"]').encode('utf-8'))
            client.shutdown(socket.SHUT_WR)
            chunks = []
            while part := client.recv(65536):
                chunks.append(part)
        reply = b''.join(chunks).decode('utf-8', errors='replace')
        return json.loads(reply[3:]) if reply.startswith('ok ') else {}
    except (OSError, ValueError):
        return {}


def _ease_out(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - x) * (1.0 - x)


def _draw_edge_glow(
    cr,
    w: int,
    h: int,
    colors: list[tuple[float, float, float]],
    *,
    turn: float,
    strength: float,
    reach_px: float,
    bloom: float,
    breath: float,
    breath_active: bool,
) -> None:
    import cairo

    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
    cr.paint()
    if strength <= 0.005 or w <= 0 or h <= 0:
        return

    cr.set_operator(cairo.OPERATOR_OVER)
    swell = (0.82 + 0.18 * math.cos(breath * 2.0 * math.pi)) if breath_active else 1.0
    settling = _ease_out(bloom)
    reach = max(8.0, reach_px * swell * (1.0 + 0.75 * settling))
    brightness = min(1.35, strength * swell * (1.0 + 0.40 * settling))

    # Entrance rises smoothly from the bottom edge during the first 40% of the bloom.
    rise = min(1.0, (1.0 - bloom) / 0.4) if bloom > 0.0 else 1.0
    if rise < 1.0:
        cr.save()
        cr.rectangle(0.0, h * (1.0 - rise), float(w), float(h))
        cr.clip()

    # Perimeter fraction per edge (clockwise: top -> right -> bottom -> left)
    perim = 2.0 * (w + h)
    f_top = w / perim
    f_right = h / perim
    f_bottom = w / perim
    f_left = h / perim

    def edge_gradient(x0: float, y0: float, x1: float, y1: float, start_f: float, span_f: float, alpha: float):
        grad = cairo.LinearGradient(x0, y0, x1, y1)
        steps = 8
        for i in range(steps + 1):
            t = i / float(steps)
            r, g, b = sample_loop(colors, turn + start_f + span_f * t)
            grad.add_color_stop_rgba(t, r, g, b, max(0.0, min(1.0, alpha)))
        return grad

    def fill_miter_strip(d0: float, d1: float, alpha: float):
        """Fill one non-overlapping mitered ring from inset d0 to d1 around all 4 edges."""
        if alpha <= 0.004 or d1 <= d0:
            return
        # Top trapezoid
        cr.set_source(edge_gradient(0.0, 0.0, float(w), 0.0, 0.0, f_top, alpha))
        cr.move_to(d0, d0)
        cr.line_to(w - d0, d0)
        cr.line_to(w - d1, d1)
        cr.line_to(d1, d1)
        cr.close_path()
        cr.fill()
        # Right trapezoid
        cr.set_source(edge_gradient(float(w), 0.0, float(w), float(h), f_top, f_right, alpha))
        cr.move_to(w - d0, d0)
        cr.line_to(w - d0, h - d0)
        cr.line_to(w - d1, h - d1)
        cr.line_to(w - d1, d1)
        cr.close_path()
        cr.fill()
        # Bottom trapezoid
        cr.set_source(edge_gradient(float(w), float(h), 0.0, float(h), f_top + f_right, f_bottom, alpha))
        cr.move_to(w - d0, h - d0)
        cr.line_to(d0, h - d0)
        cr.line_to(d1, h - d1)
        cr.line_to(w - d1, h - d1)
        cr.close_path()
        cr.fill()
        # Left trapezoid
        cr.set_source(edge_gradient(0.0, float(h), 0.0, 0.0, f_top + f_right + f_bottom, f_left, alpha))
        cr.move_to(d0, h - d0)
        cr.line_to(d0, d0)
        cr.line_to(d1, d1)
        cr.line_to(d1, h - d1)
        cr.close_path()
        cr.fill()

    # Crisp bright core edge line (0..2.5px) + smooth Gaussian-like inward falloff rings
    core = 2.5
    fill_miter_strip(0.0, core, min(1.0, 0.92 * brightness))
    rings = 10
    span = max(2.0, reach - core)
    for i in range(rings):
        d0 = core + span * (i / float(rings))
        d1 = core + span * ((i + 1) / float(rings))
        frac = (i + 0.5) / float(rings)
        alpha = 0.68 * math.exp(-3.1 * (frac ** 1.25)) * brightness
        fill_miter_strip(d0, d1, alpha)

    if rise < 1.0:
        cr.restore()


def run_overlay(*, preview_seconds: float | None = None, preview_phase: str = 'acting') -> int:
    # Override-redirect transparent border requires X11/Xwayland on compositors
    # without wlr-layer-shell (such as GNOME Mutter). Prefer X11 backend when DISPLAY exists.
    if os.environ.get('DISPLAY') and not os.environ.get('COMPUTERCTRL_GLOW_NATIVE_WAYLAND'):
        os.environ['GDK_BACKEND'] = 'x11'

    import cairo
    import gi
    gi.require_version('Gdk', '3.0')
    gi.require_version('Gtk', '3.0')
    from gi.repository import Gdk, GLib, Gtk

    display = Gdk.Display.get_default()
    if display is None:
        sys.stderr.write('screen_glow: no graphical display available\n')
        return 1

    class GlowOverlay:
        def __init__(self):
            self.window = Gtk.Window(type=Gtk.WindowType.POPUP)
            screen = self.window.get_screen()
            visual = screen.get_rgba_visual()
            if visual is not None:
                self.window.set_visual(visual)
            self.window.set_app_paintable(True)
            self.window.set_decorated(False)
            self.window.set_skip_taskbar_hint(True)
            self.window.set_skip_pager_hint(True)
            self.window.set_accept_focus(False)
            self.window.set_focus_on_map(False)
            self.window.set_keep_above(True)
            self.window.stick()

            self._position_to_monitor()
            self.window.connect('draw', self._on_draw)
            self.window.connect('realize', self._on_realize)

            self.phase = 'idle'
            self.reduced = False
            self.spec = dict(PHASE_SPECS['idle'])
            self.from_colors = list(self.spec['colors'])
            self.colors = list(self.spec['colors'])
            self.from_strength = 0.0
            self.strength = 0.0
            self.from_reach = self.spec['reach_px']
            self.reach = self.spec['reach_px']
            self.blend = 1.0
            self.bloom = 0.0
            self.turn = 0.0
            self.breath = 0.0
            self.last_tick = time.monotonic()
            self.anim_id = None
            self.visible = False
            self.polling = False
            self.stopped_at = 0.0

        def _position_to_monitor(self, stream_pos=None, stream_size=None):
            mon = display.get_primary_monitor() or display.get_monitor(0)
            geo = mon.get_geometry() if mon is not None else Gdk.Rectangle()
            x, y, w, h = geo.x, geo.y, geo.width or 1920, geo.height or 1080
            if (
                isinstance(stream_pos, (list, tuple))
                and len(stream_pos) == 2
                and isinstance(stream_size, (list, tuple))
                and len(stream_size) == 2
                and stream_size[0] > 0
                and stream_size[1] > 0
            ):
                x, y, w, h = int(stream_pos[0]), int(stream_pos[1]), int(stream_size[0]), int(stream_size[1])
            self.window.move(x, y)
            self.window.resize(w, h)

        def _on_realize(self, widget):
            # Empty input region makes the entire overlay 100% click-through.
            widget.input_shape_combine_region(cairo.Region())

        def _on_draw(self, widget, cr):
            _draw_edge_glow(
                cr,
                widget.get_allocated_width(),
                widget.get_allocated_height(),
                self.colors,
                turn=self.turn,
                strength=self.strength,
                reach_px=self.reach,
                bloom=self.bloom,
                breath=self.breath,
                breath_active=(self.spec['breath_s'] > 0 and not self.reduced),
            )
            return True

        def set_phase(self, next_phase: str, *, reduced: bool = False):
            if next_phase == self.phase and reduced == self.reduced and self.blend >= 1.0:
                return
            self.phase = next_phase
            self.reduced = reduced
            target = dict(PHASE_SPECS.get(next_phase, PHASE_SPECS['idle']))
            self.from_colors = list(self.colors)
            self.from_strength = self.strength
            self.from_reach = self.reach
            if target['intensity'] == 0.0:
                target['colors'] = list(self.colors)
                target['reach_px'] = self.reach
            self.spec = target
            if self.strength <= 0.01 and target['intensity'] > 0.0 and not reduced:
                self.bloom = 1.0
            if reduced or (self.strength <= 0.01 and target['intensity'] <= 0.0):
                self.blend = 1.0
                self._settle()
            else:
                self.blend = 0.0
            if target['intensity'] > 0.0 and not self.visible:
                self.visible = True
                self.window.show_all()
                if self.window.get_realized():
                    self.window.input_shape_combine_region(cairo.Region())
            self.last_tick = time.monotonic()
            self._update_animator()
            self.window.queue_draw()

        def _settle(self):
            self.colors = list(self.spec['colors'])
            self.strength = self.spec['intensity']
            self.reach = self.spec['reach_px']
            if self.strength <= 0.005:
                self.bloom = 0.0
                if self.visible:
                    self.visible = False
                    self.window.hide()

        def _update_animator(self):
            moving = (
                self.blend < 1.0
                or self.bloom > 0.0
                or (
                    self.strength > 0.005
                    and not self.reduced
                    and (self.spec['rotation_s'] > 0.0 or self.spec['breath_s'] > 0.0)
                )
            )
            if moving and self.anim_id is None:
                self.last_tick = time.monotonic()
                self.anim_id = GLib.timeout_add(33, self._tick)
            elif not moving and self.anim_id is not None:
                GLib.source_remove(self.anim_id)
                self.anim_id = None

        def _tick(self):
            now = time.monotonic()
            dt = max(0.001, min(0.15, now - self.last_tick))
            self.last_tick = now

            if self.blend < 1.0:
                dur = 0.48 if self.spec['intensity'] == 0.0 else (0.26 if self.from_strength == 0.0 else 0.32)
                self.blend = min(1.0, self.blend + dt / dur)
                self.colors = [
                    lerp_rgb(a, b, self.blend)
                    for a, b in zip(self.from_colors, self.spec['colors'], strict=True)
                ]
                self.strength = self.from_strength + (self.spec['intensity'] - self.from_strength) * self.blend
                self.reach = self.from_reach + (self.spec['reach_px'] - self.from_reach) * self.blend
                if self.blend >= 1.0:
                    self._settle()
            if self.bloom > 0.0:
                self.bloom = max(0.0, self.bloom - dt / 1.0)
            if self.spec['rotation_s'] > 0.0 and not self.reduced:
                self.turn = (self.turn + dt / self.spec['rotation_s']) % 1.0
            if self.spec['breath_s'] > 0.0 and not self.reduced:
                self.breath = (self.breath + dt / self.spec['breath_s']) % 1.0

            if self.visible:
                self.window.queue_draw()
            self._update_animator()
            return self.anim_id is not None

        def poll(self):
            if self.polling:
                return True
            self.polling = True

            def work():
                status = _probe_daemon()
                cfg = settings_store.load_settings()
                pending = len(settings_store.list_pending_approvals())
                GLib.idle_add(apply, status, cfg, pending)

            def apply(status, cfg, pending):
                self.polling = False
                phase, reduced = resolve_phase(status, cfg, pending_count=pending)
                if phase == 'stopped':
                    if self.stopped_at == 0.0:
                        self.stopped_at = time.monotonic()
                    elif time.monotonic() - self.stopped_at > 2.5:
                        phase = 'idle'
                else:
                    self.stopped_at = 0.0
                if status.get('streamSize'):
                    self._position_to_monitor(status.get('streamPosition'), status.get('streamSize'))
                self.set_phase(phase, reduced=reduced)
                return False

            threading.Thread(target=work, daemon=True).start()
            return True

    overlay = GlowOverlay()

    def _quit(*_):
        Gtk.main_quit()

    signal.signal(signal.SIGTERM, _quit)
    signal.signal(signal.SIGINT, _quit)

    if preview_seconds is not None:
        overlay.set_phase(preview_phase, reduced=False)
        fade_at = max(400, int((preview_seconds - 0.5) * 1000))
        GLib.timeout_add(fade_at, lambda: (overlay.set_phase('idle'), False)[1])
        GLib.timeout_add(int(preview_seconds * 1000), lambda: (Gtk.main_quit(), False)[1])
    else:
        overlay.poll()
        GLib.timeout_add(350, overlay.poll)

    Gtk.main()
    return 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == 'preview':
        seconds = float(args[1]) if len(args) > 1 else 3.5
        phase = args[2] if len(args) > 2 else 'acting'
        return run_overlay(preview_seconds=max(1.0, min(15.0, seconds)), preview_phase=phase)
    return run_overlay()


if __name__ == '__main__':
    raise SystemExit(main())
