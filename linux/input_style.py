#!/usr/bin/env python3
"""Input style: robot (default) vs human-like pacing and soft aim.

Env:
  COMPUTERCTRL_INPUT_STYLE = robot | human   (default robot)
  COMPUTERCTRL_INPUT_SPEED = float 0.25..4   (default 1.0; higher = faster)
  COMPUTERCTRL_HUMAN_AIM_INSET = 0.05..0.4   (default 0.18; margin inside hitbox)
  COMPUTERCTRL_HUMAN_POINT_JITTER = px       (default 5; bare x,y jitter when no rect)
  COMPUTERCTRL_HUMAN_USE_A11Y = 1            (prefer a11y doAction even in human mode)

Human mode:
  - curved pointer paths, key delays, click hold
  - soft aim: click a random center-biased point *inside* a target's hit area
    (mark x/y/w/h) so aims look natural but still land on the object at high rate
  - does not force extra screenshots — observe and act stay independent

Robot mode: pixel-exact centers, a11y-first taps, no timing/aim noise.
"""
from __future__ import annotations

import math
import os
import random
import time
from typing import Any, Callable, Mapping


def input_style() -> str:
    env_raw = os.environ.get('COMPUTERCTRL_INPUT_STYLE')
    if env_raw is not None and env_raw.strip() != '':
        raw = env_raw.strip().lower()
    else:
        try:
            from settings_store import load_settings
            raw = str(load_settings().get('inputStyle', 'robot')).strip().lower()
        except (ImportError, OSError, ValueError):
            raw = 'robot'
    if raw in ('human', 'natural', 'smooth', '1', 'true', 'yes', 'on'):
        return 'human'
    return 'robot'


def is_human() -> bool:
    return input_style() == 'human'


def human_prefer_a11y() -> bool:
    """If true, human mode still uses a11y doAction when available."""
    raw = (os.environ.get('COMPUTERCTRL_HUMAN_USE_A11Y') or '').strip().lower()
    return raw in ('1', 'true', 'yes', 'on')


def input_speed() -> float:
    """Multiplier: 1.0 baseline, higher is faster (shorter delays). Clamped."""
    try:
        v = float(os.environ.get('COMPUTERCTRL_INPUT_SPEED') or '1')
    except (TypeError, ValueError):
        v = 1.0
    return max(0.25, min(4.0, v))


def aim_inset() -> float:
    """Fraction of each edge to keep clear inside a hitbox (human soft aim)."""
    try:
        v = float(os.environ.get('COMPUTERCTRL_HUMAN_AIM_INSET') or '0.18')
    except (TypeError, ValueError):
        v = 0.18
    return max(0.05, min(0.4, v))


def point_jitter_px() -> float:
    """Max bare-point jitter (px) when no hitbox is known."""
    try:
        v = float(os.environ.get('COMPUTERCTRL_HUMAN_POINT_JITTER') or '5')
    except (TypeError, ValueError):
        v = 5.0
    # Slightly less jitter at higher speed
    return max(0.0, v / math.sqrt(input_speed()))


def scale_delay(seconds: float) -> float:
    """Scale a baseline delay by 1/speed (speed 2 => half the wait)."""
    return max(0.0, float(seconds) / input_speed())


def sleep_s(seconds: float) -> None:
    """Sleep `seconds` of baseline time, adjusted by INPUT_SPEED."""
    d = scale_delay(seconds)
    if d > 0:
        time.sleep(d)


def key_delay_s(ch: str | None = None) -> float:
    """Inter-key baseline delay (seconds, before speed scale). 0 in robot mode."""
    if not is_human():
        return 0.0
    base = 0.045
    if ch in (' ', '\t'):
        base = 0.07
    elif ch in ('.', ',', '!', '?', ';', ':', '\n'):
        base = 0.12
    return base * random.uniform(0.75, 1.25)


def click_hold_s() -> float:
    """Button-down hold baseline (seconds). 0 in robot mode."""
    if not is_human():
        return 0.0
    return 0.04 * random.uniform(0.8, 1.3)


def pre_click_s() -> float:
    """Hover settle after pointer arrives. 0 in robot mode."""
    if not is_human():
        return 0.0
    return 0.03 * random.uniform(0.7, 1.4)


def step_delay_s() -> float:
    """Delay between pointer path samples. 0 in robot mode."""
    if not is_human():
        return 0.0
    return 0.008 * random.uniform(0.7, 1.3)


def _ease_in_out(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def _hitbox_from_args(
    x=None, y=None, w=None, h=None, cx=None, cy=None, mark: Mapping[str, Any] | None = None,
) -> tuple[float, float, float, float, float, float]:
    """Return (x0, y0, w, h, cx, cy) for aim."""
    if mark is not None:
        mx = float(mark.get('x', mark.get('cx', 0) or 0))
        my = float(mark.get('y', mark.get('cy', 0) or 0))
        mw = float(mark.get('w') or 0)
        mh = float(mark.get('h') or 0)
        mcx = float(mark.get('cx', mx + mw / 2))
        mcy = float(mark.get('cy', my + mh / 2))
        if mw <= 0 or mh <= 0:
            # Degenerate: invent a small pad around the center so soft aim still works.
            mw = mh = 12.0
            mx, my = mcx - mw / 2, mcy - mh / 2
        return mx, my, mw, mh, mcx, mcy

    if cx is None:
        cx = x
    if cy is None:
        cy = y
    if x is None:
        x = cx
    if y is None:
        y = cy
    if w is None or h is None or float(w) <= 0 or float(h) <= 0:
        # Point target — treat as 1x1 for robot; human uses point_jitter separately.
        return float(cx), float(cy), 0.0, 0.0, float(cx), float(cy)
    # If only center + size given, derive origin.
    if x == cx and y == cy:
        x = float(cx) - float(w) / 2
        y = float(cy) - float(h) / 2
    return float(x), float(y), float(w), float(h), float(cx), float(cy)


def soft_aim(
    x=None, y=None, w=None, h=None, cx=None, cy=None,
    mark: Mapping[str, Any] | None = None,
) -> tuple[int, int]:
    """Choose a click point for the target.

    Robot: exact center (cx, cy).
    Human + hitbox: center-biased sample inside an inset of the rect so any point
    lands on the interactive object (high success) without always hitting the
    same pixel (natural for demos / games).
    Human + bare point: small jitter around (x, y).
    """
    x0, y0, bw, bh, tcx, tcy = _hitbox_from_args(x, y, w, h, cx, cy, mark)

    if not is_human():
        return int(round(tcx)), int(round(tcy))

    # Bare point — no real area known.
    if bw <= 1 or bh <= 1:
        j = point_jitter_px()
        if j <= 0:
            return int(round(tcx)), int(round(tcy))
        # Mostly near center, rarely full jitter radius.
        px = tcx + random.gauss(0, j * 0.45)
        py = tcy + random.gauss(0, j * 0.45)
        px = max(tcx - j, min(tcx + j, px))
        py = max(tcy - j, min(tcy + j, py))
        return int(round(px)), int(round(py))

    # Soft hit area: inset margins so we avoid edges/chrome of the mark.
    ins = aim_inset()
    # Cap inset so tiny buttons still have a playable area.
    pad_x = min(bw * ins, max(0.0, (bw - 4) / 2))
    pad_y = min(bh * ins, max(0.0, (bh - 4) / 2))
    left, right = x0 + pad_x, x0 + bw - pad_x
    top, bottom = y0 + pad_y, y0 + bh - pad_y
    if right <= left:
        left = right = tcx
    if bottom <= top:
        top = bottom = tcy

    # Gaussian around center, clipped to soft rect — high P(near center), always in-box.
    sx = max(1.5, (right - left) * 0.28)
    sy = max(1.5, (bottom - top) * 0.28)
    px = random.gauss(tcx, sx)
    py = random.gauss(tcy, sy)
    px = max(left, min(right, px))
    py = max(top, min(bottom, py))
    # Integer clamp after rounding so we never leave the soft zone by float edge.
    ipx, ipy = int(round(px)), int(round(py))
    ipx = max(int(math.floor(left)), min(int(math.ceil(right)), ipx))
    ipy = max(int(math.floor(top)), min(int(math.ceil(bottom)), ipy))
    # And never leave the full hitbox either.
    ipx = max(int(math.floor(x0)), min(int(math.floor(x0 + bw - 1e-9)), ipx))
    ipy = max(int(math.floor(y0)), min(int(math.floor(y0 + bh - 1e-9)), ipy))
    return ipx, ipy


def point_in_hitbox(
    px: float, py: float,
    x=None, y=None, w=None, h=None, cx=None, cy=None,
    mark: Mapping[str, Any] | None = None,
    *, use_inset: bool = False,
) -> bool:
    """Whether (px,py) lies in the target rect (optionally inset soft zone)."""
    x0, y0, bw, bh, tcx, tcy = _hitbox_from_args(x, y, w, h, cx, cy, mark)
    if bw <= 0 or bh <= 0:
        return abs(px - tcx) <= max(1.0, point_jitter_px()) and abs(py - tcy) <= max(1.0, point_jitter_px())
    if use_inset:
        ins = aim_inset()
        pad_x = min(bw * ins, max(0.0, (bw - 4) / 2))
        pad_y = min(bh * ins, max(0.0, (bh - 4) / 2))
        x0, y0 = x0 + pad_x, y0 + pad_y
        bw, bh = bw - 2 * pad_x, bh - 2 * pad_y
    return x0 <= px <= x0 + bw and y0 <= py <= y0 + bh


def _ease_in_out(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def pointer_steps(x0: float, y0: float, x1: float, y1: float) -> list[tuple[int, int]]:
    """Points from (x0,y0) to (x1,y1). Robot: single endpoint. Human: curved path."""
    x1f, y1f = float(x1), float(y1)
    end = (int(round(x1f)), int(round(y1f)))
    if not is_human():
        return [end]

    x0f, y0f = float(x0), float(y0)
    dist = math.hypot(x1f - x0f, y1f - y0f)
    if dist < 2:
        return [end]

    # Longer moves → more samples; higher speed → fewer samples.
    n = int(max(6, min(48, dist / (14.0 * input_speed()))))
    mx, my = (x0f + x1f) / 2.0, (y0f + y1f) / 2.0
    dx, dy = x1f - x0f, y1f - y0f
    plen = math.hypot(dx, dy) or 1.0
    px, py = -dy / plen, dx / plen
    bend = min(80.0, dist * 0.18) * random.uniform(-1.0, 1.0)
    cx, cy = mx + px * bend, my + py * bend

    pts: list[tuple[int, int]] = []
    for i in range(1, n + 1):
        t = _ease_in_out(i / n)
        u = 1.0 - t
        x = u * u * x0f + 2 * u * t * cx + t * t * x1f
        y = u * u * y0f + 2 * u * t * cy + t * t * y1f
        if i < n:
            x += random.uniform(-0.6, 0.6)
            y += random.uniform(-0.6, 0.6)
        pts.append((int(round(x)), int(round(y))))
    pts[-1] = end
    return pts


def _clamp_point(px: int, py: int, bounds: tuple[int, int] | None) -> tuple[int, int]:
    """Clamp a path sample into [0, w-1] x [0, h-1] when bounds are known."""
    if not bounds:
        return px, py
    w, h = int(bounds[0]), int(bounds[1])
    if w <= 0 or h <= 0:
        return px, py
    return max(0, min(w - 1, px)), max(0, min(h - 1, py))


def animate_move(
    move_abs: Callable[[int, int], None],
    x: float,
    y: float,
    last_pos: tuple[int, int] | None = None,
    bounds: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Call move_abs(x, y) along a style-appropriate path. Returns final coords.

    `bounds` is optional (w, h) of the pointer coordinate space (ScreenCast
    stream). When set, every path sample is clamped so human curve bend never
    leaves the shared region (portal "Invalid position").
    """
    target = _clamp_point(int(round(float(x))), int(round(float(y))), bounds)
    x0, y0 = last_pos if last_pos is not None else target
    x0, y0 = _clamp_point(int(x0), int(y0), bounds)
    for px, py in pointer_steps(x0, y0, target[0], target[1]):
        cpx, cpy = _clamp_point(px, py, bounds)
        move_abs(cpx, cpy)
        sleep_s(step_delay_s())
    return target


def humanize_info() -> dict:
    return {
        'style': input_style(),
        'speed': input_speed(),
        'human': is_human(),
        'aimInset': aim_inset() if is_human() else 0.0,
        'pointJitter': point_jitter_px() if is_human() else 0.0,
        'preferA11y': human_prefer_a11y() if is_human() else True,
    }
