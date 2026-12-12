#!/usr/bin/env python3
"""computerctrl — OS Computer Use harness. The desktop analog of BrowserCTRL: an
agent-drivable see/act loop over a real display. Two backends behind one CLI,
selected by environment:

  x11    : import (screenshot) + xdotool (input). Works on any X display,
           incl. an isolated Xvfb sandbox. No consent gating.
  wayland: XDG Screenshot + RemoteDesktop portals (one consent/session via the
           wayland_input.py daemon). Validated on real GNOME/Fedora.

Grounding (the reason coordinate-blind clicking fails): `scan` builds a
set-of-marks the way current CU agents (UI-TARS, Agent-S2, OmniParser) do —
a hybrid of the accessibility tree (roles/names/coords, when the a11y bus is
live) and OCR (Tesseract, always works), rendered as numbered boxes on the
screenshot. The agent then acts on mark #N (`tap`, `find`) instead of guessing
pixels. Marks are cached so tap/find need no re-scan.

Action verbs mirror BrowserCTRL so flows/agents transfer:
  screenshot <out.png>      size
  move <x> <y>              click <x> <y> [--button left|right|middle] [--double]
  drag <x1> <y1> <x2> <y2>  moverel <dx> <dy>   scroll <amount>
  type "<text>"             key <keyseq>        (e.g. Return, ctrl+l)
  windows                   activate/movewin/sizewin/closewin <ref>   describe <x> <y>
  scan [out.png]            find <text>         tap <n> [--double]
"""
import os, sys, subprocess, json, re, argparse, math, random, time

# Small OCR jobs otherwise fan out over every CPU and compete with the desktop.
os.environ.setdefault('OMP_THREAD_LIMIT', '1')
os.environ.setdefault('MAGICK_THREAD_LIMIT', '2')

# Resolve sibling modules when invoked through a symlink outside this checkout.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

def _detect_backend():
    explicit = os.environ.get('COMPUTERCTRL_BACKEND')
    if explicit:
        return explicit
    legacy = os.environ.get('OSCU_BACKEND')
    if legacy:
        sys.stderr.write('Warning: OSCU_BACKEND is deprecated; use COMPUTERCTRL_BACKEND instead.\n')
        return legacy
    session_type = os.environ.get('XDG_SESSION_TYPE', '').strip().lower()
    if session_type == 'x11':
        return 'x11'
    if session_type == 'wayland':
        return 'wayland'
    if os.environ.get('WAYLAND_DISPLAY') and not os.environ.get('DISPLAY', '').startswith(':9'):
        return 'wayland'
    return 'x11'


BACKEND = _detect_backend()

# ---- state paths (never world-readable /tmp defaults) -----------------------
# Marks, scan PNGs, diff JSON live under $XDG_STATE_HOME/computerctrl/ (or
# ~/.local/state/computerctrl/). The Wayland control socket lives under
# $XDG_RUNTIME_DIR/computerctrl/ (falls back to the state dir). Override the
# whole tree with COMPUTERCTRL_STATE_DIR; per-file env vars still win.
def state_dir():
    override = os.environ.get('COMPUTERCTRL_STATE_DIR')
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return os.path.join(xdg, 'computerctrl')
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')

def runtime_dir():
    """Ephemeral control-plane paths (socket). Falls back to state_dir()."""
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
    """Create/overwrite a file with mode from the first moment (no 0644 window)."""
    parent = os.path.dirname(path)
    if parent:
        ensure_dir(parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, mode)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        payload = data if isinstance(data, bytes) else str(data).encode('utf-8')
        os.write(fd, payload)
    finally:
        os.close(fd)

def secure_json_dump(obj, path, mode=0o600):
    secure_write(path, json.dumps(obj), mode=mode)

def chmod_private(path, mode=0o600):
    try:
        os.chmod(path, mode)
    except OSError:
        pass

# Where scan caches the last set-of-marks so tap/find need no re-scan.
_STATE = state_dir()
MARKS_CACHE = os.environ.get('COMPUTERCTRL_MARKS') or os.path.join(_STATE, 'marks.json')
SIG_CACHE = MARKS_CACHE + '.sig'      # last scan's pixel signature (unchanged-screen cache)
DEFAULT_SCAN = os.path.join(_STATE, 'scan.png')
DEFAULT_WAIT = os.path.join(_STATE, 'wait.png')
DEFAULT_VERIFY = os.path.join(_STATE, 'verify.png')
DEFAULT_OVERVIEW = os.path.join(_STATE, 'overview.png')
DIFF_CACHE = os.environ.get('COMPUTERCTRL_DIFF') or os.path.join(_STATE, 'prev.json')
DEFAULT_WL_SOCK = os.environ.get('COMPUTERCTRL_WL_SOCK') or os.path.join(runtime_dir(), 'wayland.sock')
TINY_SIDE = int(os.environ.get('COMPUTERCTRL_TINY_SIDE', '16'))

def _read_sig():
    try:
        with open(SIG_CACHE) as saved:
            return saved.read().strip()
    except Exception:
        return None

def _write_sig(sig):
    try:
        secure_write(SIG_CACHE, sig or '')
    except Exception:
        pass

def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)

# ---- humanize (opt-in pointer path; teleport remains the default) ----------
# This is deliberately separate from input_style.py.  Humanize changes the
# *route* to a target; input_style still owns soft-aim and key/click pacing.
# Human path samples are dispatched through guarded_move/guarded_click below,
# never through a free-standing xdotool command chain.
_HUMANIZE_OVERRIDE = None
_HOVER_MS_OVERRIDE = None
_FOCUS_EXPECTATION = (None, None)

def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)

def _env_int(name, default):
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return int(default)

def _env_truthy(name):
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')

def set_humanize(on=None, hover_ms=None):
    """Set command-local overrides; None leaves the environment in control."""
    global _HUMANIZE_OVERRIDE, _HOVER_MS_OVERRIDE
    if on is not None:
        _HUMANIZE_OVERRIDE = bool(on)
    if hover_ms is not None:
        _HOVER_MS_OVERRIDE = max(0, int(hover_ms))

def humanize_wanted(explicit=None):
    if explicit is not None:
        return bool(explicit)
    if _HUMANIZE_OVERRIDE is not None:
        return bool(_HUMANIZE_OVERRIDE)
    return _env_truthy('COMPUTERCTRL_HUMANIZE')

def fitts_duration_ms(distance, width=1.0, a=None, b=None):
    """Fitts' law T = a + b*log2(D/W + 1), in milliseconds."""
    a = _env_float('COMPUTERCTRL_HUMAN_A', 50.0) if a is None else float(a)
    b = _env_float('COMPUTERCTRL_HUMAN_B', 150.0) if b is None else float(b)
    return a + b * math.log2(max(0.0, float(distance)) / max(1.0, float(width)) + 1.0)

def bezier_point(p0, p1, p2, p3, t):
    u = 1.0 - t
    return (
        (u ** 3) * p0[0] + 3 * (u ** 2) * t * p1[0] + 3 * u * (t ** 2) * p2[0] + (t ** 3) * p3[0],
        (u ** 3) * p0[1] + 3 * (u ** 2) * t * p1[1] + 3 * u * (t ** 2) * p2[1] + (t ** 3) * p3[1],
    )

def min_jerk_progress(u):
    return 10.0 * (u ** 3) - 15.0 * (u ** 4) + 6.0 * (u ** 5)

def click_inset(bx, by, w, h, rng=None):
    """Return a safe 25--75% click point, always inside even a tiny hitbox."""
    rng = rng if rng is not None else random.Random()
    bx, by, w, h = int(bx), int(by), max(1, int(w)), max(1, int(h))
    pad_x = min(max(2, min(4, w // 4)), max(0, (w - 1) // 2))
    pad_y = min(max(2, min(4, h // 4)), max(0, (h - 1) // 2))
    lo_x, hi_x = max(bx + pad_x, int(round(bx + w * .25))), min(bx + w - 1 - pad_x, int(round(bx + w * .75)))
    lo_y, hi_y = max(by + pad_y, int(round(by + h * .25))), min(by + h - 1 - pad_y, int(round(by + h * .75)))
    if hi_x < lo_x: lo_x = hi_x = bx + (w - 1) // 2
    if hi_y < lo_y: lo_y = hi_y = by + (h - 1) // 2
    return rng.randint(lo_x, hi_x), rng.randint(lo_y, hi_y)

def _fitts_width(distance, target_w=None):
    floor = _env_float('COMPUTERCTRL_HUMAN_MIN_W', 12.0)
    return max(floor, float(target_w if target_w is not None else max(12.0, distance * .08)))

def _path_step_count(distance, duration_ms):
    cap = max(2, _env_int('COMPUTERCTRL_HUMAN_MAX_STEPS', 28))
    steps = max(2, min(cap, int(round(max(distance / 9.0, duration_ms / 36.0)))))
    if distance < 40: steps = min(steps, 8)
    elif distance < 80: steps = min(steps, 12)
    return steps

def human_path(x0, y0, x1, y1, target_w=None, rng=None):
    """Pure Bezier/min-jerk path generation; safe to test without a display."""
    rng = rng if rng is not None else random.Random()
    x0, y0, x1, y1 = map(float, (x0, y0, x1, y1))
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    duration_ms = fitts_duration_ms(distance, _fitts_width(distance, target_w))
    if distance < .5:
        return [(round(x1), round(y1))], max(duration_ms, 1.0)
    ux, uy = dx / distance, dy / distance
    px, py = -uy, ux
    short = distance < _env_float('COMPUTERCTRL_HUMAN_STRAIGHT_MAX_D', 130.0)
    bulge = rng.uniform(0, .03 if short else .28) * distance * rng.choice((-1.0, 1.0))
    c1 = (x0 + dx * .30 + px * bulge, y0 + dy * .30 + py * bulge)
    c2 = (x0 + dx * .70 + px * bulge * .45, y0 + dy * .70 + py * bulge * .45)
    jitter = _env_float('COMPUTERCTRL_HUMAN_JITTER', 1.2)
    if short: jitter = min(jitter, .35)
    steps = _path_step_count(distance, duration_ms)

    def samples(a, b, c, d, count, end):
        pts = []
        for i in range(count + 1):
            qx, qy = bezier_point(a, b, c, d, min_jerk_progress(i / count))
            if 0 < i < count and jitter:
                qx += rng.gauss(0, jitter); qy += rng.gauss(0, jitter)
            pts.append((round(qx), round(qy)))
        pts[-1] = (round(end[0]), round(end[1]))
        return pts

    overshoot = _env_float('COMPUTERCTRL_HUMAN_OVERSHOOT', .08)
    allow_overshoot = (not short and overshoot > 0
                       and distance >= _env_float('COMPUTERCTRL_HUMAN_OVERSHOOT_MIN_D', 180.0))
    if allow_overshoot:
        ox, oy = x1 + ux * overshoot * distance, y1 + uy * overshoot * distance
        main = max(2, int(steps * .75)); correction = max(2, steps - main)
        pts = samples((x0, y0),
                      (x0 + (ox - x0) * .30 + px * bulge * .6, y0 + (oy - y0) * .30 + py * bulge * .6),
                      (x0 + (ox - x0) * .70 + px * bulge * .24, y0 + (oy - y0) * .70 + py * bulge * .24),
                      (ox, oy), main, (ox, oy))
        pts += samples((ox, oy), (ox + (x1 - ox) * .35, oy + (y1 - oy) * .35),
                       (ox + (x1 - ox) * .70, oy + (y1 - oy) * .70), (x1, y1), correction, (x1, y1))[1:]
        duration_ms *= 1 + min(.25, overshoot)
    else:
        pts = samples((x0, y0), c1, c2, (x1, y1), steps, (x1, y1))
    deduped = []
    for point in pts:
        if not deduped or point != deduped[-1]: deduped.append(point)
    return deduped, duration_ms

def resolve_hover_ms(explicit=None, rng=None):
    if explicit is None:
        explicit = _HOVER_MS_OVERRIDE
    if explicit is not None:
        return max(0, int(explicit))
    lo = max(0, _env_int('COMPUTERCTRL_HUMAN_HOVER_MIN', 80))
    hi = max(lo, _env_int('COMPUTERCTRL_HUMAN_HOVER_MAX', 180))
    return (rng if rng is not None else random.Random()).randint(lo, hi)

def human_move_to(x, y, target_w=None, rng=None, dry_run=False):
    """Move point-by-point through guarded backend calls; never batch past stop."""
    x, y = int(x), int(y)
    dry = dry_run or _env_truthy('COMPUTERCTRL_HUMAN_DRY')
    try:
        cur = cursorpos(); x0, y0 = int(cur.get('x', x)), int(cur.get('y', y))
    except Exception:
        x0, y0 = x, y
    points, duration_ms = human_path(x0, y0, x, y, target_w=target_w, rng=rng)
    if not dry:
        delay = duration_ms / 1000.0 / max(1, len(points) - 1)
        for px, py in points[1:]:
            guarded_move(px, py)
            if delay > 0: time.sleep(delay)
    return {'points': points, 'duration_ms': duration_ms, 'from': [x0, y0], 'to': [x, y]}

def human_click_at(x, y, button='left', double=False, bbox=None, hover_ms=None, rng=None):
    """Humanized path plus guarded click; soft-aim owns hitboxes in its mode."""
    rng = rng if rng is not None else random.Random()
    tx, ty, target_w = int(x), int(y), None
    if bbox is not None:
        bx, by, bw, bh = bbox
        target_w = max(_env_float('COMPUTERCTRL_HUMAN_MIN_W', 12), min(int(bw), int(bh)))
        try:
            from input_style import is_human, soft_aim
            tx, ty = soft_aim(mark={'x': bx, 'y': by, 'w': bw, 'h': bh,
                                    'cx': int(x), 'cy': int(y)}) if is_human() else click_inset(bx, by, bw, bh, rng)
        except Exception:
            tx, ty = click_inset(bx, by, bw, bh, rng)
    human_move_to(tx, ty, target_w=target_w, rng=rng)
    hover = resolve_hover_ms(hover_ms, rng)
    if hover and not _env_truthy('COMPUTERCTRL_HUMAN_DRY'):
        time.sleep(hover / 1000.0)
    guarded_click_here(tx, ty, button, double)
    return {'at': [tx, ty], 'hover_ms': hover}

def human_drag_to(x1, y1, x2, y2, dnd=False, rng=None):
    """Humanized drag whose X11 press/move/release events remain guarded."""
    human_move_to(x1, y1, rng=rng)
    if not dnd and hasattr(be, 'drag_human_path') and not _env_truthy('COMPUTERCTRL_HUMAN_DRY'):
        points, duration_ms = human_path(x1, y1, x2, y2, rng=rng)
        be.drag_human_path(points, duration_ms)
        return {'from': [int(x1), int(y1)], 'to': [int(x2), int(y2)], 'dnd': False}
    guarded_drag(x1, y1, x2, y2, dnd=dnd)
    return {'from': [int(x1), int(y1)], 'to': [int(x2), int(y2)], 'dnd': bool(dnd)}

def pointer_move(x, y, target_w=None):
    return human_move_to(x, y, target_w=target_w) if humanize_wanted() else guarded_move(int(x), int(y))

def pointer_click(x, y, button='left', double=False, bbox=None, hover_ms=None):
    return (human_click_at(x, y, button, double, bbox, hover_ms)
            if humanize_wanted() else guarded_click(int(x), int(y), button, double))

# ---- unified trace (align actions/screenshots with browser network logs) -----
# Every command appends one JSONL event stamped with epoch-ms (a host-common
# wall clock — podman shares the host kernel clock) plus a monotonic counter for
# strict intra-process ordering. A BrowserCTRL HAR's per-request wallTime is the same
# epoch clock, so `computerctrl timeline` can merge screenshots + actions +
# network on one timeline. Enable with COMPUTERCTRL_TRACE=<path.jsonl>.
TRACE = os.environ.get('COMPUTERCTRL_TRACE')

# Value-bearing fields that must not leak into stdout/trace by default.
# COMPUTERCTRL_ECHO_VALUES=1 restores verbose (DANGEROUS — secrets in logs).
_VALUE_KEYS = frozenset({'text', 'value', 'password', 'secret', 'content', 'clipboard'})

def echo_values():
    return os.environ.get('COMPUTERCTRL_ECHO_VALUES', '') == '1'

def redact_value(text):
    """Stdout/trace redaction for typed content. Opt out with COMPUTERCTRL_ECHO_VALUES=1."""
    if text is None:
        return text
    s = str(text)
    if echo_values():
        return s
    return f'[redacted {len(s)} chars]'

def redact_record(rec):
    """Copy of rec with value-bearing string fields redacted (unless ECHO_VALUES)."""
    if echo_values():
        return rec
    out = {}
    for k, v in rec.items():
        if k in _VALUE_KEYS and isinstance(v, str):
            out[k] = redact_value(v)
        else:
            out[k] = v
    return out

def trace_event(rec):
    if not TRACE:
        return
    import time as _t
    rec = redact_record(dict(rec))
    rec.setdefault('t', int(_t.time() * 1000))     # epoch ms (host-common)
    rec.setdefault('mono_ns', _t.perf_counter_ns())
    rec.setdefault('tool', 'computerctrl')
    try:
        parent = os.path.dirname(TRACE)
        if parent:
            ensure_dir(parent)
        with open(TRACE, 'a') as f:
            f.write(json.dumps(rec) + '\n')
        chmod_private(TRACE)
    except Exception:
        pass

# ---------------------------------------------------------------- grounding ---
def _ocr_tsv_to_marks(tsv_text, scale=1, conf_min=40):
    """Parse one Tesseract TSV pass into native-coordinate word groups."""
    lines = {}                                         # line-key -> [words sorted by x]
    for row in tsv_text.splitlines()[1:]:
        c = row.split('\t')
        if len(c) < 12 or c[0] != '5':                 # level 5 == word
            continue
        try:
            conf = float(c[10])
            left, top = int(c[6])//scale, int(c[7])//scale      # back to native coords
            w, h = int(c[8])//scale, int(c[9])//scale
        except ValueError:
            continue
        text = c[11].strip()
        if conf < conf_min or not text:
            continue
        lines.setdefault((c[2], c[3], c[4]), []).append(
            {'t': text, 'x0': left, 'y0': top, 'x1': left+w, 'y1': top+h, 'c': conf})
    out = []
    for words in lines.values():
        words.sort(key=lambda w: w['x0'])
        seg = [words[0]]
        for w in words[1:]:
            # split when the inter-word gap exceeds ~1 char-width of the prev word
            prev = seg[-1]
            charw = max((prev['x1']-prev['x0']) / max(len(prev['t']), 1), 6)
            if w['x0'] - prev['x1'] > max(charw * 1.6, 22):
                out.append(_seg_mark(seg)); seg = [w]
            else:
                seg.append(w)
        out.append(_seg_mark(seg))
    return out

def _ocr_one_pass(img, scale=2, preprocess=None, conf_min=40, pre_scale=1, psms=('11',)):
    """Run an optional ImageMagick preprocessing pass followed by OCR."""
    work = img
    total_scale = max(1, int(scale)) * max(1, int(pre_scale))
    if pre_scale and pre_scale != 1:
        work = img.replace('.png', f'_pre{pre_scale}.png')
        if sh('convert', img, '-resize', f'{pre_scale * 100}%', work).returncode != 0:
            return []
        chmod_private(work)
    if preprocess:
        prepared = work.replace('.png', '_prep.png')
        if sh('convert', work, *preprocess, prepared).returncode != 0:
            return []
        chmod_private(prepared); work = prepared
    src = work
    if scale and scale != 1:
        src = work.replace('.png', f'_x{scale}.png')
        if sh('convert', work, '-resize', f'{scale * 100}%', src).returncode != 0:
            src, total_scale = work, max(1, int(pre_scale))
        else:
            chmod_private(src)
    out = []
    for psm in psms:
        result = sh('tesseract', src, 'stdout', '--psm', str(psm), 'tsv')
        if result.returncode == 0:
            out.extend(_ocr_tsv_to_marks(result.stdout, scale=total_scale, conf_min=conf_min))
    return out

def _is_ocr_junk(text):
    """Reject repeated-glyph OCR noise such as `eee`, while preserving `OK`."""
    letters = [c.lower() for c in (text or '') if c.isalpha()]
    if not letters:
        return True
    if len(letters) >= 3 and len(set(letters)) == 1:
        return True
    return len(letters) >= 4 and max(letters.count(c) for c in set(letters)) >= max(3, int(.7 * len(letters)))

def _ocr_correct_label(text):
    """Correct narrow, known OCR confusions in short form labels."""
    raw = (text or '').strip(); compact = raw.lower().replace(' ', '')
    fixes = {'eniail': 'Email', 'emai1': 'Email', 'emaii': 'Email', 'emall': 'Email',
             'emai': 'Email', 'email': 'Email', 'fistname': 'First name',
             'firstnane': 'First name', 'iagre': 'I agree', 'iagres': 'I agree'}
    return fixes.get(compact, raw)

def ocr_marks(img, scale=2):
    """Multi-pass OCR, including accent-button-friendly preprocessing."""
    passes = [
        (scale, None, 40, 1, ('11',)),
        (max(scale, 2), ['-colorspace', 'Gray', '-negate'], 35, 1, ('11',)),
        (max(scale, 3), ['-colorspace', 'Gray', '-normalize', '-sigmoidal-contrast', '8x50%'], 35, 1, ('11',)),
        (max(scale, 3), ['-colorspace', 'Gray', '-threshold', '55%', '-negate'], 30, 1, ('11', '7')),
        (1, ['-colorspace', 'Gray', '-auto-threshold', 'OTSU', '-negate'], 20, 4, ('7', '11')),
        (max(scale, 2), ['-colorspace', 'Gray', '-level', '5%,40%', '-negate'], 25, 2, ('7', '11')),
    ]
    merged = []
    for sc, prep, conf_min, pre_sc, psms in passes:
        for mark in _ocr_one_pass(img, sc, prep, conf_min, pre_sc, psms):
            mark['text'] = _ocr_correct_label(mark.get('text'))
            hit = next((old for old in merged
                        if abs(old['cx'] - mark['cx']) < 18 and abs(old['cy'] - mark['cy']) < 14), None)
            if hit is None:
                merged.append(mark)
                continue
            score = lambda m: (not _is_ocr_junk(m.get('text')), len(m.get('text', '')) >= 3,
                               len(m.get('text', '')), m.get('conf', 0))
            if score(mark) > score(hit):
                hit.update(mark)
    return merged

def _seg_mark(seg):
    x0 = min(w['x0'] for w in seg); y0 = min(w['y0'] for w in seg)
    x1 = max(w['x1'] for w in seg); y1 = max(w['y1'] for w in seg)
    return {'text': ' '.join(w['t'] for w in seg), 'x': x0, 'y': y0,
            'w': x1-x0, 'h': y1-y0, 'cx': x0+(x1-x0)//2, 'cy': y0+(y1-y0)//2,
            'conf': round(sum(w['c'] for w in seg)/len(seg)), 'src': 'ocr'}

def accent_button_marks(img):
    """Propose OCR marks from primary-color button regions (Submit/Confirm/etc.)."""
    import collections
    accent = os.environ.get('COMPUTERCTRL_ACCENT', '#5b9fd4')
    mask = img.replace('.png', '_accent-mask.png')
    if sh('convert', img, '-fuzz', '10%', '-fill', 'white', '-opaque', accent,
          '-fill', 'black', '+opaque', 'white', mask).returncode != 0:
        return []
    chmod_private(mask)
    result = sh('convert', mask, '-define', 'connected-components:verbose=true',
                '-define', 'connected-components:area-threshold=500',
                '-connected-components', '8', 'null:')
    actions = ('Submit', 'Confirm', 'Next', 'Continue', 'Save', 'Apply', 'Cancel', 'OK', 'Done', 'Send')
    out = []
    for line in result.stdout.splitlines():
        match = re.match(r'^\s*\d+:\s+(\d+)x(\d+)\+(\d+)\+(\d+)\s', line.strip())
        if not match:
            continue
        w, h, x, y = (int(v) for v in match.groups())
        if not (48 <= w <= 1400 and 22 <= h <= 72 and w * h >= 900):
            continue
        crop = img.replace('.png', f'_accent-{x}-{y}.png')
        if sh('convert', img, '-crop', f'{w}x{h}+{x}+{y}', '+repage', crop).returncode != 0:
            continue
        votes = []
        for index, prep in enumerate((
            ['-resize', '300%', '-colorspace', 'Gray', '-level', '5%,40%', '-negate'],
            ['-resize', '400%', '-colorspace', 'Gray', '-contrast-stretch', '5%x5%', '-threshold', '50%'],
        )):
            prepared = crop.replace('.png', f'_accent-v{index}.png')
            if sh('convert', crop, *prep, prepared).returncode != 0:
                continue
            for psm in ('7', '8'):
                text = ''.join(sh('tesseract', prepared, 'stdout', '--psm', psm,
                                   '-c', 'tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz').stdout.split())
                if text and not _is_ocr_junk(text): votes.append(text)
        if not votes:
            continue
        raw = collections.Counter(votes).most_common(1)[0][0]
        word = next((action for action in actions if action.lower() == raw.lower()
                     or action.lower().startswith(raw.lower()) or raw.lower().startswith(action[:4])), None)
        if not word:
            continue
        tw = min(w, max(64, len(word) * 12)); tx = x + max(0, (w - tw) // 2)
        out.append({'text': word, 'x': tx, 'y': y, 'w': tw, 'h': h,
                    'cx': tx + tw // 2, 'cy': y + h // 2,
                    'conf': 90, 'src': 'ocr', 'accent': True})
    return out

def agree_checkbox_marks(text_marks):
    """Create a checkbox hitbox left of a genuine `I agree` OCR label."""
    out = []
    for mark in text_marks:
        raw = (mark.get('text') or '').strip(); text = raw.lower()
        if 'agree' not in text or any(token in text for token in ('check ', 'click ', 'must agree', 'fill exactly', 'instruction')):
            continue
        if not (text.startswith(('i agree', '@', '|')) or 'agree to the' in text or text == 'agree'):
            continue
        side = max(12, min(18, int(mark.get('h') or 14) + 2))
        glued = raw[:1] in '@|[]7□☐'
        x = int(mark['x']) + 2 if glued else max(0, int(mark['x']) - side - 6)
        y = int(mark['cy']) - side // 2
        out.append({'text': 'I agree', 'role': 'check box', 'checkbox': True,
                    'x': x, 'y': y, 'w': side, 'h': side,
                    'cx': x + side // 2, 'cy': y + side // 2, 'conf': 90, 'src': 'icon'})
    return out

def _input_border_rects(img):
    """Find dark-theme empty input rectangles without depending on AT-SPI."""
    border = os.environ.get('COMPUTERCTRL_INPUT_BORDER', '#2d3a4f')
    mask, dilated = img.replace('.png', '_input-mask.png'), img.replace('.png', '_input-dilate.png')
    if sh('convert', img, '-fuzz', '12%', '-fill', 'white', '-opaque', border,
          '-fill', 'black', '+opaque', 'white', mask).returncode != 0:
        return []
    if sh('convert', mask, '-morphology', 'Dilate', 'Disk:1.5', dilated).returncode != 0:
        return []
    result = sh('convert', dilated, '-define', 'connected-components:verbose=true',
                '-define', 'connected-components:area-threshold=800', '-connected-components', '8', 'null:')
    rects = []
    for line in result.stdout.splitlines():
        match = re.match(r'^\s*\d+:\s+(\d+)x(\d+)\+(\d+)\+(\d+)\s+', line.strip())
        if not match:
            continue
        w, h, x, y = (int(v) for v in match.groups())
        if not (90 <= w <= 450 and 24 <= h <= 70):
            continue
        if not any(color in line for color in ('srgb(255', 'srgb(254', 'gray(255)', 'gray(254)', 'srgb(0,0,0)', 'gray(0)')):
            continue
        rects.append({'x': x + 2, 'y': y + 2, 'w': max(1, w - 4), 'h': max(1, h - 4),
                      'cx': x + w // 2, 'cy': y + h // 2})
    kept = []
    for rect in sorted(rects, key=lambda value: -(value['w'] * value['h'])):
        if not any(abs(rect['cx'] - old['cx']) < 24 and abs(rect['cy'] - old['cy']) < 16 for old in kept):
            kept.append(rect)
    return kept

def labeled_input_marks(img, text_marks):
    """Pair a bordered entry with its short label to support iframe/srcdoc fill."""
    labels = [mark for mark in text_marks if 0 < len(mark.get('text', '')) <= 40
              and len(mark.get('text', '').split()) <= 5 and not any(word in mark.get('text', '').lower()
              for word in ('click ', 'type ', 'instruction', 'iframe', 'must '))]
    out, used = [], set()
    for rect in _input_border_rects(img):
        picked = None
        for index, label in enumerate(labels):
            if index in used:
                continue
            right = (rect['x'] >= int(label['x']) + int(label['w']) - 24
                     and rect['x'] <= int(label['x']) + int(label['w']) + 100
                     and abs(rect['cy'] - int(label['cy'])) <= max(rect['h'], 28))
            below = (rect['y'] >= int(label['y']) + int(label['h']) - 6
                     and rect['y'] <= int(label['y']) + int(label['h']) + 56
                     and abs(rect['cx'] - int(label['cx'])) <= max(rect['w'] // 2, 80))
            if right or below:
                distance = abs(rect['cx'] - int(label['cx'])) + abs(rect['cy'] - int(label['cy']))
                key = (0 if right else 1, distance)
                if picked is None or key < picked[0]: picked = (key, index, label, right)
        if picked is None:
            text, layout = 'input', 'unknown'
        else:
            _, index, label, right = picked; used.add(index); text, layout = label['text'], ('right' if right else 'below')
        out.append({**rect, 'text': text, 'role': 'entry', 'input': True,
                    'layout': layout, 'conf': 92, 'src': 'icon'})
    return out

# Host / agent UI exclusion — default substrings for windows that photobomb scans
# (agent terminals, computerctrl itself). Override with COMPUTERCTRL_HOST_EXCLUDE
# (comma-separated) or COMPUTERCTRL_HOST_EXCLUDE=0 to disable.
_DEFAULT_HOST_EXCLUDE = (
    'claude', 'computerctrl', 'computer-use', 'computerctrl hud',
    'cursor', 'opencode', 'gemini',
)

def host_exclude_substrings():
    raw = os.environ.get('COMPUTERCTRL_HOST_EXCLUDE')
    if raw is not None:
        if raw.strip() in ('0', 'none', 'off', ''):
            return ()
        return tuple(s.strip().lower() for s in raw.split(',') if s.strip())
    return _DEFAULT_HOST_EXCLUDE

def is_host_label(text):
    t = (text or '').lower()
    if not t:
        return False
    return any(s in t for s in host_exclude_substrings())

def point_in_rects(cx, cy, rects):
    for x, y, w, h in rects:
        if x <= cx <= x + w and y <= cy <= y + h:
            return True
    return False

def sane_host_rects(rects, screen_w=None, screen_h=None):
    """Drop host rects that are uselessly huge (e.g. application nodes covering
    the whole desktop) — those would wipe the entire mark set."""
    sw = screen_w or 0
    sh = screen_h or 0
    area_limit = (sw * sh * 0.55) if (sw and sh) else None
    out = []
    for x, y, w, h in rects:
        if w <= 0 or h <= 0:
            continue
        # Never treat near-fullscreen shells as a host crop region.
        if area_limit is not None and (w * h) >= area_limit:
            continue
        if sw and w >= sw * 0.9 and sh and h >= sh * 0.9:
            continue
        out.append((x, y, w, h))
    return out

def filter_host_marks(marks, host_rects=None, screen_w=None, screen_h=None):
    """Drop marks that are clearly agent/host UI (by label or host window rect).

    a11y walk already skips host frames; this pass also drops OCR/icon noise whose
    center sits inside a host window rectangle, and any mark whose text still
    matches a host label (e.g. stray OCR of the agent pane title).
    """
    host_rects = sane_host_rects(host_rects or [], screen_w, screen_h)
    out = []
    for m in marks:
        if is_host_label(m.get('text')):
            continue
        if host_rects and point_in_rects(m.get('cx', 0), m.get('cy', 0), host_rects):
            continue
        out.append(m)
    return out

def atspi_marks(screen_w=None, screen_h=None, host_rects_out=None):
    """Accessibility-tree grounding: interactive elements with role+name+coords —
    the precise complement to OCR (real roles + hit rects, and it names icon-only
    buttons OCR can't read). Works on a live desktop bus (GNOME); empty in minimal
    containers. Filtered to reduce noise: keep NAMED elements and genuinely
    interactive controls; drop anonymous text containers and anything off-screen.
    Skips host/agent frames (see host_exclude_substrings)."""
    try:
        import pyatspi
    except Exception:
        return []
    # Always keep these (icon buttons often have no name — that's the whole point)
    INTERACTIVE = {'push button', 'toggle button', 'radio button', 'check box',
                   'menu item', 'check menu item', 'radio menu item', 'combo box',
                   'entry', 'password text', 'tab', 'link', 'slider', 'spin button'}
    # Keep these ONLY if they carry a real name (skip empty layout containers)
    NAMED_ONLY = {'text', 'label', 'list item', 'tree item', 'menu', 'icon', 'heading', 'page tab'}
    # Only real windows contribute host crop rects — not "application" nodes
    # (those often report desktop-sized extents and would blank the mark set).
    FRAME_ROLES = {'frame', 'window', 'application'}
    HOST_RECT_ROLES = {'frame', 'window'}
    sw = screen_w or 100000; sh_ = screen_h or 100000
    out = []
    host_rects = host_rects_out if host_rects_out is not None else []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception:
        return []
    def walk(node, idxpath, depth=0):
        if depth > 45 or len(out) > 500:
            return
        try:
            role = node.getRoleName()
            name = (node.name or '').strip()
            # Skip entire host/agent windows so their UI is not in the mark set.
            if role in FRAME_ROLES and is_host_label(name):
                if role in HOST_RECT_ROLES:
                    try:
                        ex = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                        if ex.width > 0 and ex.height > 0:
                            # Reject desktop-sized host rects (see sane_host_rects).
                            if not (ex.width >= sw * 0.9 and ex.height >= sh_ * 0.9):
                                host_rects.append((ex.x, ex.y, ex.width, ex.height))
                    except Exception:
                        pass
                return
            keep = role in INTERACTIVE or (role in NAMED_ONLY and name)
            if keep:
                st = node.getState()
                if st.contains(pyatspi.STATE_SHOWING) and st.contains(pyatspi.STATE_VISIBLE):
                    ex = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                    on_screen = (ex.width > 0 and ex.height > 0 and ex.width < 1600
                                 and 0 <= ex.x < sw and 0 <= ex.y < sh_)
                    if on_screen and not is_host_label(name or role):
                        # apath = child-index path from the desktop root; lets tap
                        # navigate straight back to THIS node (no re-walk).
                        out.append({'text': (name or role), 'role': role,
                                    'x': ex.x, 'y': ex.y, 'w': ex.width, 'h': ex.height,
                                    'cx': ex.x + ex.width//2, 'cy': ex.y + ex.height//2,
                                    'conf': 100, 'src': 'a11y', 'apath': idxpath})
        except Exception:
            pass
        try:
            for i in range(node.childCount):
                walk(node.getChildAtIndex(i), idxpath + [i], depth+1)
        except Exception:
            pass
    try:
        for i in range(desktop.childCount):
            walk(desktop.getChildAtIndex(i), [i])
    except Exception:
        pass
    return out

def atspi_action_by_path(apath, role, name):
    """Navigate straight to a node via its stored child-index path and invoke its
    action — no tree walk (fast, and avoids the dbind warnings that a full walk
    trips on stale app caches). Verifies role+name still match before acting, so
    a shifted tree fails safe to the caller's coordinate fallback."""
    try:
        import pyatspi
        node = pyatspi.Registry.getDesktop(0)
        for i in apath:
            node = node.getChildAtIndex(i)
            if node is None:
                return None
        if node.getRoleName() != role or (node.name or role) != name:
            return None                            # tree changed -> fail safe
        act = node.queryAction()
        if act.nActions > 0:
            aname = act.getName(0) or 'action'
            act.doAction(0)
            return aname
    except Exception:
        return None
    return None

def _ocr_icon_label(img, mark):
    """OCR a tiny icon crop with single-glyph modes; returns an A--Z label."""
    x, y, w, h = (int(mark[key]) for key in ('x', 'y', 'w', 'h'))
    crop = img.replace('.png', f'_icon-{x}-{y}.png')
    # A small pad keeps anti-aliased letter edges while excluding neighbouring UI.
    if sh('convert', img, '-crop', f'{w + 4}x{h + 4}+{max(0, x - 2)}+{max(0, y - 2)}',
          '+repage', '-resize', '800%', crop).returncode != 0:
        return ''
    votes = []
    for index, prep in enumerate((
        ['-colorspace', 'Gray', '-normalize'],
        ['-colorspace', 'Gray', '-negate', '-threshold', '45%'],
        ['-colorspace', 'Gray', '-auto-threshold', 'OTSU'],
    )):
        prepared = crop.replace('.png', f'_icon-v{index}.png')
        if sh('convert', crop, *prep, prepared).returncode != 0:
            continue
        for psm in ('10', '8', '7'):
            text = ''.join(sh('tesseract', prepared, 'stdout', '--psm', psm,
                               '-c', 'tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz').stdout.split()).upper()
            if len(text) == 1 and text.isalpha(): votes.append(text)
    if not votes:
        return ''
    from collections import Counter
    label, count = Counter(votes).most_common(1)[0]
    return label if count >= 2 or label in 'ABCDE' else ''

def icon_marks(img, text_marks=None):
    """Vision-based region proposals for icon-only buttons — the OmniParser-style
    answer to controls OCR can't read (toolbar icons, dialog glyphs, a bare
    'OK'). Edges -> close into blobs -> connected components; keep icon-sized,
    roughly-square regions that DON'T overlap a text mark. The agent then taps
    the numbered icon by sight. Self-contained (ImageMagick), unlike the a11y bus."""
    text_marks = text_marks or []
    r = sh('convert', img, '-colorspace', 'Gray', '-edge', '1', '-threshold', '28%',
           '-morphology', 'Close', 'Diamond:1',
           '-define', 'connected-components:verbose=true',
           '-define', 'connected-components:area-threshold=16',
           '-connected-components', '8', 'null:')
    out = []
    for line in r.stdout.splitlines():
        line = line.strip()
        m = re.match(r'^\d+:\s+(\d+)x(\d+)\+(\d+)\+(\d+)\s', line)
        if not m:
            continue
        w, h, x, y = (int(v) for v in m.groups())
        area = w * h
        if not (6 <= w <= 130 and 6 <= h <= 130):      # includes eroded 12px buttons
            continue
        ar = w / h
        if ar < 0.25 or ar > 4:                        # not a thin rule/long bar
            continue
        if area > 130 * 130 * 0.95:
            continue
        cx, cy = x + w // 2, y + h // 2
        # skip regions that sit on recognized text (OCR already covers those)
        if any(t['x']-4 <= cx <= t['x']+t['w']+4 and t['y']-4 <= cy <= t['y']+t['h']+4
               for t in text_marks):
            continue
        out.append({'text': '', 'x': x, 'y': y, 'w': w, 'h': h,
                    'cx': cx, 'cy': cy, 'conf': 0, 'src': 'icon'})
    # de-cluster near-duplicate proposals, cap the count so the overlay stays legible
    out.sort(key=lambda m: (m['cy'], m['cx']))
    kept = []
    for m in out:
        if any(abs(m['cx']-k['cx']) < 8 and abs(m['cy']-k['cy']) < 8 for k in kept):
            continue
        kept.append(m)
    kept = kept[:120]
    for mark in kept:
        if min(mark['w'], mark['h']) <= 32 and max(mark['w'], mark['h']) <= 40:
            label = _ocr_icon_label(img, mark)
            if label:
                mark['text'], mark['conf'] = label, 75
    # A single high-confidence icon per letter avoids duplicated A--E proposals.
    best = {}
    for mark in kept:
        text = mark.get('text', '')
        if len(text) == 1 and text in 'ABCDE':
            if text not in best or mark.get('conf', 0) > best[text].get('conf', 0): best[text] = mark
    return [mark for mark in kept if not (len(mark.get('text', '')) == 1 and mark['text'] in 'ABCDE'
                                           and best.get(mark['text']) is not mark)]

def atspi_do_action(role, name, cx, cy, tol=10):
    """Invoke an accessible element's OWN action (AT-SPI doAction) instead of
    clicking a pixel — immune to overlap, scroll, and coordinate drift. Re-walks
    the live tree to find the node matching (role, name, ~center) from the cached
    mark, then does its first action ('click'/'activate'/'press'). Returns the
    action name on success, None if not found / no action (caller falls back to a
    coordinate click)."""
    try:
        import pyatspi
    except Exception:
        return None
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception:
        return None
    hit = [None]
    def walk(node, depth=0):
        if depth > 45 or hit[0]:
            return
        try:
            if node.getRoleName() == role and (node.name or role) == name:
                ex = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                if abs(ex.x + ex.width // 2 - cx) <= tol and abs(ex.y + ex.height // 2 - cy) <= tol:
                    hit[0] = node; return
        except Exception:
            pass
        try:
            for i in range(node.childCount):
                walk(node.getChildAtIndex(i), depth + 1)
        except Exception:
            pass
    try:
        for i in range(desktop.childCount):
            walk(desktop.getChildAtIndex(i))
    except Exception:
        pass
    node = hit[0]
    if not node:
        return None
    try:
        act = node.queryAction()
        if act.nActions > 0:
            aname = act.getName(0) or 'action'
            act.doAction(0)
            return aname
    except Exception:
        pass
    return None

# Roles worth invoking an accessibility action on (a label/text has none — going
# straight to a coordinate click avoids a pointless full-tree walk per tap).
ACTIONABLE_ROLES = {'push button', 'toggle button', 'radio button', 'check box',
                    'menu item', 'check menu item', 'radio menu item', 'combo box',
                    'link', 'tab', 'page tab', 'slider', 'spin button', 'icon'}

def validate_visual_target(m):
    if m.get('guard'):
        from observation_guard import validate_guard
        from desktop_accessibility import active_window
        from PIL import Image
        current = active_window() if BACKEND == 'wayland' else None
        path = os.path.join(state_dir(), 'target-check.png')
        scope = None
        if BACKEND == 'wayland':
            frame = be.grab_frame(path)
            if not frame.get('ok'):
                raise RuntimeError('Fresh target check unavailable; no input sent')
            scope = frame.get('captureId')
        elif not be.screenshot(path):
            raise RuntimeError('Fresh target check unavailable; no input sent')
        with Image.open(path) as image:
            validate_guard(m['guard'], image, current['id'] if current else None, scope=scope)

def smart_click(m, button='left', double=False):
    """Click a mark the most reliable way available.

    Robot: interactive a11y marks use doAction; otherwise exact center click.
    Human: soft-aim a center-biased point inside the mark's hitbox (any point in
    the interactive area is fine — good for UI demos and game hitboxes). Optional
    COMPUTERCTRL_HUMAN_USE_A11Y=1 restores a11y-first even in human mode.
    """
    ensure_input_allowed()
    if not m:
        return 'none'
    validate_visual_target(m)
    if is_tiny_mark(m) and not (m.get('src') == 'a11y' and m.get('role') in ACTIONABLE_ROLES):
        m = prepare_tiny_target(m) or m
    if humanize_wanted():
        bbox = tuple(m[key] for key in ('x', 'y', 'w', 'h')) if all(key in m for key in ('x', 'y', 'w', 'h')) else None
        pointer_click(m['cx'], m['cy'], button, double, bbox=bbox)
        return 'human'

    use_a11y = True
    try:
        from input_style import is_human, human_prefer_a11y, soft_aim
        if is_human() and not human_prefer_a11y():
            use_a11y = False
    except Exception:
        soft_aim = None

    if (BACKEND != 'wayland' and use_a11y and m.get('src') == 'a11y' and m.get('role') in ACTIONABLE_ROLES
            and button == 'left' and not double):
        # fast path: navigate the stored index path; fall back to a scoped walk
        act = None
        if m.get('apath') is not None:
            act = atspi_action_by_path(m['apath'], m.get('role', ''), m.get('text', ''))
        if not act:
            act = atspi_do_action(m.get('role', ''), m.get('text', ''), m['cx'], m['cy'])
        if act:
            return f'a11y:{act}'

    if soft_aim is not None:
        ax, ay = soft_aim(mark=m)
    else:
        ax, ay = int(m['cx']), int(m['cy'])
    pointer_click(ax, ay, button, double)
    if ax != m.get('cx') or ay != m.get('cy'):
        return f'coord soft@({ax},{ay})'
    return 'coord'

def _dedup_rank(mark):
    """Keep named tiny icons and accent words ahead of generic OCR blobs."""
    if mark.get('src') == 'a11y': return 0
    if mark.get('src') == 'icon' and mark.get('text'): return 1
    if mark.get('accent') and mark.get('src') == 'ocr': return 2
    if mark.get('src') == 'ocr': return 3
    if mark.get('src') == 'icon': return 4
    return 5

def dedup(marks):
    """Drop coincident marks while retaining the most actionable one."""
    marks = sorted(marks, key=_dedup_rank)
    kept = []
    for m in marks:
        if any(abs(m['cx']-k['cx']) < 14 and abs(m['cy']-k['cy']) < 12 for k in kept):
            continue
        kept.append(m)
    return kept

def is_tiny_mark(mark):
    try:
        return int(mark.get('w') or 0) < TINY_SIDE or int(mark.get('h') or 0) < TINY_SIDE
    except (TypeError, ValueError):
        return False

def force_icon_rescan(window=None, out=None):
    return be.scan(out or DEFAULT_SCAN, window=window, cache=False, icons=True)

def prepare_tiny_target(mark):
    """Re-ground a tiny target and prefer a nearby labeled icon over raw coords."""
    try:
        marks, _ = force_icon_rescan()
    except Exception:
        return None
    x, y = int(mark.get('cx', 0)), int(mark.get('cy', 0))
    candidates = [item for item in marks if item.get('src') == 'icon' and item.get('text')
                  and (not mark.get('text') or item['text'].casefold() == mark['text'].casefold())
                  and abs(int(item['cx']) - x) <= 28 and abs(int(item['cy']) - y) <= 28]
    return min(candidates, key=lambda item: abs(int(item['cx']) - x) + abs(int(item['cy']) - y)) if candidates else None

def guarded_raw_click(x, y, button='left', double=False):
    """An explicit coordinate command stays at the requested point.

    Grounded taps have their own target validation; never silently redirect a
    raw click based on an unrelated cached mark nearby.
    """
    x, y = int(x), int(y)
    result = pointer_click(x, y, button, double)
    return {'via': 'human' if humanize_wanted() else 'coord', 'rescanned': False,
            'at': result.get('at', [x, y]) if isinstance(result, dict) else [x, y]}

class X11:
    name = 'x11'
    def screenshot(self, out):
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        ok = sh('import', '-window', 'root', out).returncode == 0
        if ok:
            chmod_private(out)
        return ok
    def size(self):
        return sh('xdotool', 'getdisplaygeometry').stdout.strip()
    def move(self, x, y):
        # Track last pos for human pathing (xdotool can't query cheaply mid-run).
        last = getattr(self, '_last_pos', None)
        try:
            from input_style import animate_move, is_human
            if is_human() and last is not None:
                def _abs(px, py):
                    sh('xdotool', 'mousemove', '--sync', str(px), str(py))
                    self._last_pos = (px, py)
                animate_move(_abs, x, y, last_pos=last)
                return
        except Exception:
            pass
        sh('xdotool', 'mousemove', '--sync', str(int(x)), str(int(y)))
        self._last_pos = (int(x), int(y))

    def moverel(self, dx, dy):
        sh('xdotool', 'mousemove_relative', '--', str(dx), str(dy))
        try:
            lx, ly = getattr(self, '_last_pos', (0, 0))
            self._last_pos = (lx + int(dx), ly + int(dy))
        except Exception:
            pass

    def click(self, x, y, button='left', double=False):
        try:
            from input_style import click_hold_s, pre_click_s, sleep_s, is_human
        except Exception:
            is_human = lambda: False  # noqa: E731
            sleep_s = pre_click_s = click_hold_s = None
        self.move(x, y)
        # srcdoc/iframe controls can ignore an immediate ButtonPress after a
        # pointer warp; give the compositor a short focus settle.
        time.sleep(0.06)
        b = {'left': '1', 'middle': '2', 'right': '3'}[button]
        if is_human and is_human() and sleep_s:
            sleep_s(pre_click_s())
            # hold-aware click via mousedown/up (xdotool click is one shot)
            for _ in range(2 if double else 1):
                sh('xdotool', 'mousedown', b)
                sleep_s(click_hold_s())
                sh('xdotool', 'mouseup', b)
                sleep_s(0.06)
            return
        sh('xdotool', 'click', '--clearmodifiers', '--repeat', '2' if double else '1', '--delay', '60', b)
        if not double:
            time.sleep(0.05)

    def click_here(self, button='left', double=False):
        """Click without a second warp after a humanized path has landed."""
        b = {'left': '1', 'middle': '2', 'right': '3'}[button]
        sh('xdotool', 'click', '--clearmodifiers', '--repeat', '2' if double else '1', '--delay', '60', b)
        if not double:
            time.sleep(0.02)

    def drag_human_path(self, points, duration_ms):
        """Press, follow a human path, release; gate every X11 event."""
        if not points:
            return
        ensure_input_allowed(); sh('xdotool', 'mousedown', '1')
        delay = float(duration_ms) / 1000.0 / max(1, len(points) - 1)
        try:
            for x, y in points[1:]:
                ensure_input_allowed()
                sh('xdotool', 'mousemove', '--sync', str(int(x)), str(int(y)))
                if delay > 0: time.sleep(delay)
        except Exception:
            # Releasing a held button is the sole fail-open safety cleanup when
            # a new kill latch blocks the next path sample.
            sh('xdotool', 'mouseup', '1')
            raise
        ensure_input_allowed(); sh('xdotool', 'mouseup', '1')
        self._last_pos = tuple(map(int, points[-1]))

    def drag(self, x1, y1, x2, y2, dnd=False):
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        if not dnd:
            self.move(x1, y1)
            sh('xdotool', 'mousedown', '1')
            try:
                from input_style import is_human, pointer_steps, sleep_s, step_delay_s
                if is_human():
                    for px, py in pointer_steps(x1, y1, x2, y2):
                        sh('xdotool', 'mousemove', '--sync', str(px), str(py))
                        sleep_s(step_delay_s())
                    sh('xdotool', 'mouseup', '1')
                    self._last_pos = (x2, y2)
                    return
            except Exception:
                pass
            for i in range(1, 11):
                x = round(x1 + (x2-x1)*i/10); y = round(y1 + (y2-y1)*i/10)
                sh('xdotool', 'mousemove', str(x), str(y))
            sh('xdotool', 'mouseup', '1')
            self._last_pos = (x2, y2)
            return
        # GTK/Qt drag-and-drop needs: press, cross the drag threshold slowly so
        # the toolkit *starts* a DnD (a fast jump reads as a click), sustained
        # paced motion, a hover pause at the target so the drop site activates,
        # drop. Timings are env-tunable (COMPUTERCTRL_DND_* in seconds) because
        # different toolkits/apps want different pacing.
        grab = os.environ.get('COMPUTERCTRL_DND_GRAB', '0.15')
        step = os.environ.get('COMPUTERCTRL_DND_STEP', '0.03')
        hover = os.environ.get('COMPUTERCTRL_DND_HOVER', '0.4')
        chain = ['mousemove', '--sync', str(x1), str(y1), 'mousedown', '1', 'sleep', grab]
        for d in (3, 6, 10):                       # slow threshold crossing
            chain += ['mousemove', '--sync', str(x1+d), str(y1+d), 'sleep', '0.05']
        for i in range(1, 21):                     # paced main travel
            x = round(x1 + (x2-x1)*i/20); y = round(y1 + (y2-y1)*i/20)
            chain += ['mousemove', '--sync', str(x), str(y), 'sleep', step]
        chain += ['sleep', hover, 'mouseup', '1']  # hover so the drop target arms
        sh('xdotool', *chain)
    def type(self, text):
        # Robot: fixed 40ms (historical). Human: delay scaled by INPUT_SPEED.
        try:
            from input_style import is_human, scale_delay
            if is_human():
                # xdotool --delay is ms between keys; use average baseline.
                ms = max(1, int(scale_delay(0.045) * 1000))
                sh('xdotool', 'type', '--delay', str(ms), text)
                return
        except Exception:
            pass
        sh('xdotool', 'type', '--delay', '40', text)

    def key(self, seq):
        sh('xdotool', 'key', seq)
    def scroll(self, amount):
        b = '4' if int(amount) > 0 else '5'
        for _ in range(abs(int(amount))): sh('xdotool', 'click', b)

    def strokes(self, plan_file, ox, oy, colors=None, swatch_x=70, swatch_y0=196, swatch_dy=16):
        """Batch stroke executor — the speed layer for real painting/drawing.
        Reads a plan {grid, palette, runs:{colorIdx:[(x0,x1,y),...]}} in canvas
        coords, selects each palette swatch by index, then executes that color's
        runs as CHAINED xdotool commands (hundreds of strokes per process) —
        ~100x fewer subprocess spawns than one drag() per stroke. Every stroke
        is still a real mouse drag through the GUI."""
        plan = json.load(open(plan_file))
        ox, oy = int(ox), int(oy)
        want = None if colors is None else {str(c) for c in colors}
        done = 0
        for ci in sorted(plan['runs'], key=int):
            if want is not None and ci not in want:
                continue
            runs = plan['runs'][ci]
            # select palette swatch for this color index
            sy = swatch_y0 + int(ci) * swatch_dy
            self.click(swatch_x, sy)
            chain, per = [], 0
            for x0, x1, y in runs:
                # --sync guarantees the pointer really is at the target before
                # press/release — without it, GTK motion compression turns
                # inter-stroke moves into painted diagonals.
                chain += ['mousemove', '--sync', str(ox+x0), str(oy+y), 'mousedown', '1',
                          'mousemove', '--sync', str(ox+x1), str(oy+y), 'mouseup', '1']
                per += 1
                if per >= 150:                       # keep argv well under limits
                    sh('xdotool', *chain); chain, per = [], 0
            if chain:
                sh('xdotool', *chain)
            done += len(runs)
            print(f'color {ci}: {len(runs)} strokes ({done} total)', flush=True)
        return done

    # ---- set-of-marks grounding -------------------------------------------
    def _geom(self, wid):
        g = sh('xdotool', 'getwindowgeometry', '--shell', wid).stdout
        d = dict(l.split('=', 1) for l in g.strip().splitlines() if '=' in l)
        return int(d.get('X', 0)), int(d.get('Y', 0)), int(d.get('WIDTH', 0)), int(d.get('HEIGHT', 0))

    def scan(self, out=None, window=None, cache=True, icons=False, thorough=False, region=None):
        """Build set-of-marks. Two optimizations:
        - window=<ref>: OCR only that window's pixels (much faster; the annotated
          image is small = fewer vision tokens). Marks are offset back to
          absolute screen coords so tap/click still work anywhere.
        - cache: if the captured pixels are byte-identical to the last scan
          (rescans-to-verify are common), skip OCR entirely and reuse the marks.
        """
        if out is None:
            out = DEFAULT_SCAN
        ensure_dir(os.path.dirname(out) or state_dir())
        from PIL import Image, ImageDraw, ImageFont
        import hashlib
        from observation_guard import make_guard
        from desktop_accessibility import active_window
        context_window = active_window() if self.name == 'wayland' else None
        shot = os.path.splitext(out)[0] + '_raw.png'
        ox = oy = 0
        if window is not None:
            if self.name == 'wayland':
                raise RuntimeError('Wayland window geometry is unavailable. Use inspect for window/control names, or scan --region x,y,w,h from a screenshot.')
            wid = self._resolve(window)
            if not wid:
                raise RuntimeError(f'No window matching {window!r}')
            ox, oy, _, _ = self._geom(wid)
            sh('import', '-window', wid, shot)                 # just this window
        else:
            if not self.screenshot(shot):
                raise RuntimeError('scan failed: screenshot unavailable')
        chmod_private(shot)
        captured_at = time.time()
        capture_scope = getattr(self, '_last_capture', {}).get('captureId') if self.name == 'wayland' else None
        with Image.open(shot) as source:
            pixels = source.convert('RGB')
        capture_size = pixels.size if window is None else None
        if region:
            if window:
                raise ValueError('Choose either --window or --region')
            x, y, w, h = map(int, region.split(','))
            if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > pixels.width or y+h > pixels.height:
                raise ValueError('Scan region must fit inside the screenshot')
            pixels = pixels.crop((x, y, x+w, y+h))
            pixels.save(shot)
            ox, oy = x, y
        sw, sh_ = pixels.size
        context = repr((pixels.size, ox, oy, self.name, icons, thorough,
                        host_exclude_substrings(), context_window and context_window['id'], capture_scope)).encode()
        sig = hashlib.sha256(context + pixels.tobytes()).hexdigest()
        def render(marks):
            canvas = pixels.copy()
            draw = ImageDraw.Draw(canvas)
            font = ImageFont.load_default(size=13)
            for m in marks:
                x, y = m['x'] - ox, m['y'] - oy
                color = {'a11y': 'red', 'ocr': 'yellow', 'icon': 'lime'}[m['src']]
                draw.rectangle((x, y, x+max(m['w'],8), y+max(m['h'],8)), outline=color)
                draw.text((x+1, max(0,y-14)), str(m['id']), fill=color, font=font)
            canvas.save(out)
            chmod_private(out)
        if cache and sig and sig == _read_sig() and os.path.exists(MARKS_CACHE):
            marks = load_marks()
            for mark in marks:
                mark['guard'] = make_guard(mark, pixels, (ox,oy), context_window['id'] if context_window else None, capture_size, captured_at, capture_scope)
            secure_json_dump(marks, MARKS_CACHE)
            render(marks)  # Every requested output exists, even on a cache hit.
            return marks, out
        # a11y is desktop-absolute; only meaningful for full-screen scans
        ocr = ocr_marks(shot) if thorough else _ocr_one_pass(shot, scale=1)
        base = ocr + agree_checkbox_marks(ocr)
        if thorough:
            base += accent_button_marks(shot) + labeled_input_marks(shot, ocr)
        host_rects = []
        if window is None and not region and self.name != 'wayland':
            base = atspi_marks(sw, sh_, host_rects_out=host_rects) + base
        if icons:                                          # vision region proposals
            base = base + icon_marks(shot, ocr)
        # Drop agent/host UI so the mark set targets the user's apps, not us.
        # Pass screen size so near-fullscreen host rects are ignored.
        base = filter_host_marks(base, host_rects, screen_w=sw, screen_h=sh_)
        marks = dedup(base)
        for i, m in enumerate(marks, 1):
            m['id'] = i
        for m in marks:                                        # local -> absolute
            if m['src'] != 'a11y':
                m['x'] += ox; m['y'] += oy; m['cx'] += ox; m['cy'] += oy
            m['guard'] = make_guard(m, pixels, (ox,oy), context_window['id'] if context_window else None, capture_size, captured_at, capture_scope)
        render(marks)
        secure_json_dump(marks, MARKS_CACHE)
        _write_sig(sig)
        return marks, out

    def windows(self):
        ids = sh('xdotool', 'search', '--onlyvisible', '--name', '.').stdout.split()
        out = []
        for wid in ids:
            name = sh('xdotool', 'getwindowname', wid).stdout.strip()
            if not name:
                continue
            g = sh('xdotool', 'getwindowgeometry', '--shell', wid).stdout
            geo = dict(l.split('=', 1) for l in g.strip().splitlines() if '=' in l)
            out.append({'id': wid, 'name': name[:50],
                        'x': int(geo.get('X', -1)), 'y': int(geo.get('Y', -1)),
                        'w': int(geo.get('WIDTH', 0)), 'h': int(geo.get('HEIGHT', 0))})
        return out

    def _resolve(self, ref):
        # id -> title substring -> WM_CLASS (apps are named by their tab/doc, so
        # "firefox"/"chrome" only match via class, not the visible title).
        if str(ref).isdigit():
            return str(ref)
        for w in self.windows():
            if str(ref).lower() in w['name'].lower():
                return w['id']
        byclass = sh('xdotool', 'search', '--onlyvisible', '--class', str(ref)).stdout.split()
        return byclass[0] if byclass else None
    def activate(self, ref):
        wid = self._resolve(ref)
        if wid: sh('xdotool', 'windowactivate', '--sync', wid); sh('xdotool', 'windowraise', wid)
        return wid
    def movewin(self, ref, x, y):
        wid = self._resolve(ref)
        if wid: sh('xdotool', 'windowmove', wid, str(x), str(y))
        return wid
    def sizewin(self, ref, w, h):
        wid = self._resolve(ref)
        if wid: sh('xdotool', 'windowsize', wid, str(w), str(h))
        return wid
    def closewin(self, ref):
        wid = self._resolve(ref)
        if wid: sh('xdotool', 'windowclose', wid)
        return wid
    def describe(self, x, y):
        w = sh('xdotool', 'search', '--onlyvisible', '--name', '.').stdout.split()
        hit = None
        for cand in w:
            g = sh('xdotool', 'getwindowgeometry', '--shell', cand).stdout
            geo = dict(l.split('=', 1) for l in g.strip().splitlines() if '=' in l)
            gx, gy, gw, gh = int(geo.get('X', 0)), int(geo.get('Y', 0)), int(geo.get('WIDTH', 0)), int(geo.get('HEIGHT', 0))
            if gx <= int(x) <= gx+gw and gy <= int(y) <= gy+gh:
                name = sh('xdotool', 'getwindowname', cand).stdout.strip()
                hit = {'id': cand, 'name': name[:50], 'x': gx, 'y': gy, 'w': gw, 'h': gh}
        return hit

def annotate(src, dst, marks):
    """Draw numbered boxes on the screenshot via ImageMagick (no PIL dep)."""
    args = ['convert', src, '-strokewidth', '1']
    palette = {'a11y': 'red', 'ocr': 'yellow', 'icon': 'lime'}
    for m in marks:
        x, y, w, h = m['x'], m['y'], max(m['w'], 8), max(m['h'], 8)
        color = palette.get(m['src'], 'yellow')
        args += ['-stroke', color, '-fill', 'none',
                 '-draw', f'rectangle {x},{y} {x+w},{y+h}',
                 '-stroke', 'none', '-fill', color, '-pointsize', '13',
                 '-annotate', f'+{x+1}+{max(y-1,11)}', str(m['id'])]
    args.append(dst)
    if sh(*args).returncode == 0:
        chmod_private(dst)

def grid_overlay(src, dst, major=100):
    """Overlay a labeled coordinate grid so a human/agent can read the exact
    pixel of ANY point — icons, canvas positions, unlabeled controls — straight
    off the image. This is the universal fallback for targets that have no OCR
    text and no a11y node: minor lines every major/2 px, labeled majors every
    `major` px. Works on any app, no detection required."""
    dim = sh('identify', '-format', '%w %h', src).stdout.split()
    if len(dim) != 2:
        return False
    W, H = int(dim[0]), int(dim[1])
    minor = max(major // 2, 10)
    args = ['convert', src, '-strokewidth', '1']
    args += ['-stroke', 'rgba(0,180,255,0.25)']
    for x in range(0, W, minor): args += ['-draw', f'line {x},0 {x},{H}']
    for y in range(0, H, minor): args += ['-draw', f'line 0,{y} {W},{y}']
    args += ['-stroke', 'rgba(255,0,0,0.40)']
    for x in range(0, W, major): args += ['-draw', f'line {x},0 {x},{H}']
    for y in range(0, H, major): args += ['-draw', f'line 0,{y} {W},{y}']
    args += ['-stroke', 'none', '-fill', 'red', '-pointsize', '11']
    for x in range(0, W, major):
        for y in range(0, H, major):
            args += ['-annotate', f'+{x+1}+{y+11}', f'{x},{y}']
    args.append(dst)
    ok = sh(*args).returncode == 0
    if ok:
        chmod_private(dst)
    return ok

class Wayland:
    name = 'wayland'
    # Real-desktop backend for GNOME/Fedora Wayland. Screenshot goes through the
    # XDG Screenshot portal (proven); input goes through the RemoteDesktop portal
    # (per-session consent + a PipeWire stream for absolute pointer motion),
    # driven by wayland_input.py which keeps one consented session alive.
    HELPER = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'wayland_input.py')
    SOCK = DEFAULT_WL_SOCK
    # Verbs that must never spawn a one-shot RemoteDesktop session (that
    # re-prompts consent and can hang CLI/agent probes for minutes).
    _NO_ONESHOT = frozenset({'status', 'cursorpos', 'frame', 'frame_meta'})
    # Mutations that are slow under human mode / long text. Never oneshot after
    # a successful send — the daemon is still working; re-auth mid-type breaks input.
    _LONG_VERBS = frozenset({'type', 'click', 'drag', 'move', 'key'})

    def _sock_timeout(self, a):
        """Seconds to wait for a daemon response. Human type/click need more than 2s."""
        verb = str(a[0]) if a else ''
        # Explicit override for agents / tests.
        env = os.environ.get('COMPUTERCTRL_SOCK_TIMEOUT')
        if env:
            try:
                return max(1.0, float(env))
            except (TypeError, ValueError):
                pass
        if verb in ('status', 'cursorpos', 'frame_meta'):
            return 2.0
        if verb == 'frame':
            return 5.0
        if verb == 'type':
            text = str(a[1]) if len(a) > 1 else ''
            try:
                from input_style import is_human, input_speed
                if is_human():
                    # ~0.05s/char baseline scaled by speed, plus headroom.
                    return max(30.0, 0.2 * len(text) / max(0.25, input_speed()) + 10.0)
            except Exception:
                pass
            return max(15.0, 0.05 * len(text) + 5.0)
        if verb in ('click', 'drag', 'move'):
            try:
                from input_style import is_human
                if is_human():
                    return 30.0
            except Exception:
                pass
            return 10.0
        if verb in ('key', 'scroll'):
            return 8.0
        return 10.0

    def _in(self, *a, oneshot=None):
        # Prefer a running daemon (one consent for the whole run). Optional
        # one-shot fallback re-prompts — disabled for status/cursorpos.
        # Critical: after a successful connect+send, NEVER oneshot on timeout —
        # human type of a URL can exceed a short recv timeout while the daemon is
        # still typing; spawning CreateSession mid-stream breaks Notify*.
        # Sends the per-session token the daemon wrote to the state dir.
        import socket, json
        verb = str(a[0]) if a else ''
        if oneshot is None:
            oneshot = False
        # sock_token lives under state_dir (not /tmp); MCP private sessions
        # isolate via XDG_STATE_HOME / COMPUTERCTRL_STATE_DIR.
        try:
            tok = open(os.path.join(state_dir(), 'sock_token')).read().strip()
        except Exception:
            tok = ''
        timeout = self._sock_timeout(a)
        connected = False
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(min(3.0, timeout))  # connect should be fast
            s.connect(self.SOCK)
            connected = True
            s.settimeout(timeout)
            from control_client import envelope
            request = envelope(a)
            if verb in ('type', 'key', 'paste'):
                request['focus'] = list(_FOCUS_EXPECTATION)
            s.sendall((tok + '\n' + json.dumps(request)).encode())
            s.shutdown(socket.SHUT_WR)
            # Read full response (long type/click replies are still small JSON).
            chunks = []
            while True:
                try:
                    part = s.recv(65536)
                except socket.timeout:
                    if chunks:
                        break  # partial — try parse what we have
                    raise
                if not part:
                    break
                chunks.append(part)
                # Daemon replies are single-shot small messages; stop when we
                # have a complete-looking frame (newline-terminated or full ok/err).
                joined = b''.join(chunks)
                if joined.startswith(b'ok') or joined.startswith(b'err'):
                    # Prefer complete JSON after "ok "
                    if joined.startswith(b'ok\n') or joined.startswith(b'err '):
                        break
                    if joined.startswith(b'ok '):
                        body = joined[3:]
                        try:
                            json.loads(body.decode())
                            break
                        except Exception:
                            continue  # still reading
            s.close()
            resp = b''.join(chunks).decode()
            if resp.startswith('err'):
                sys.stderr.write('wayland input: ' + resp + '\n')
                return resp
            if resp.startswith('ok '):
                try: return json.loads(resp[3:])
                except Exception: return resp
            return resp
        except socket.timeout:
            # Connected + sent: daemon may still be executing (human type/path).
            # Do NOT oneshot — that CreateSession races the live session.
            sys.stderr.write(
                f'wayland input: timeout after {timeout:.1f}s waiting for daemon '
                f'verb={verb!r} (not re-authing; increase COMPUTERCTRL_SOCK_TIMEOUT '
                f'or INPUT_SPEED if needed)\n'
            )
            return {
                'ok': False,
                'error': 'daemon_timeout',
                'verb': verb,
                'timeout': timeout,
                'message': (
                    'Daemon still handling the previous command (common for human '
                    'type/click). Wait and retry; do not re-authorize.'
                ),
            }
        except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
            # Only pure connection failures may oneshot (daemon not running).
            if connected:
                # Sent something then socket died — do not oneshot mid-flight.
                sys.stderr.write(f'wayland input: connection lost after send: {e}\n')
                return {
                    'ok': False,
                    'error': 'daemon_connection_lost',
                    'verb': verb,
                    'detail': str(e),
                }
            if not oneshot:
                return {
                    'alive': False,
                    'session': False,
                    'error': 'daemon_not_running',
                    'socket': self.SOCK,
                    'recovery': (
                        'Start the Wayland input daemon and approve the GNOME '
                        'share-screen/remote-control dialog, or via MCP call '
                        'computer_authorize_input. '
                        'CLI: COMPUTERCTRL_BACKEND=wayland python3 wayland_input.py daemon'
                    ),
                }
            r = sh('python3', self.HELPER, *[str(x) for x in a])
            if r.returncode != 0:
                sys.stderr.write(r.stderr or 'wayland input failed\n')
            return r
    def screenshot(self, out):
        """Prefer live PipeWire frame from the input daemon; fall back to portal.

        Stream frames are ~instant and stay fresh for game loops. Portal
        Screenshot is the offline/no-daemon path (and first-grant consent).
        Set COMPUTERCTRL_FORCE_PORTAL_SHOT=1 to skip the stream.
        """
        self._last_capture = {}
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        force_portal = os.environ.get('COMPUTERCTRL_FORCE_PORTAL_SHOT', '').strip() in (
            '1', 'true', 'yes', 'on',
        )
        if not force_portal:
            # Wait briefly for the first stream frame after authorize.
            import time as _t
            deadline = _t.time() + float(os.environ.get('COMPUTERCTRL_FRAME_WAIT_S', '2.5'))
            while _t.time() < deadline:
                fr = self._in('frame', out)
                if isinstance(fr, dict) and fr.get('ok'):
                    self._last_capture = fr
                    chmod_private(out)
                    return True
                if isinstance(fr, dict) and fr.get('error') in ('session_closed', 'capture_unavailable'):
                    raise RuntimeError('Screen capture ended; restart screen access from the tray')
                # Unavailable buffer → no point spinning
                if isinstance(fr, dict) and fr.get('error') == 'frame_buffer_unavailable':
                    break
                _t.sleep(0.05)
        r = sh('python3', os.path.join(os.path.dirname(os.path.realpath(__file__)), 'portal_shot.py'), '60')
        if r.returncode != 0:
            return False
        # portal saves to its own path and prints "OK file://..."; copy to `out`
        for tok in r.stdout.split():
            if tok.startswith('file://'):
                src = tok[7:].replace('%20', ' ')
                sh('cp', src, out)
                chmod_private(out)
                return True
        return False

    def frame_meta(self):
        r = self._in('frame_meta')
        return r if isinstance(r, dict) else {'error': str(r)}

    def grab_frame(self, out, image_format='png', max_width=None):
        """Force stream frame only (no portal fallback)."""
        self._last_capture = {}
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        cmd = ['frame', out]
        if image_format != 'png' or max_width is not None:
            cmd.append(image_format or 'png')
            if max_width is not None:
                cmd.append(str(int(max_width)))
        fr = self._in(*cmd)
        if isinstance(fr, dict) and fr.get('ok'):
            self._last_capture = fr
            chmod_private(out)
        return fr if isinstance(fr, dict) else {'ok': False, 'error': str(fr)}

    def size(self):
        meta = self.frame_meta()
        if meta.get('width') and meta.get('height'):
            return f'{meta["width"]} {meta["height"]}'
        raise RuntimeError('Screen size unavailable: start screen access first')
    # OCR/grid grounding is display-agnostic — reuse the X11 image pipeline on a
    # portal screenshot. Only raw input differs between backends.
    scan = X11.scan
    _geom = X11._geom
    def _resolve(self, ref): return None                 # no xdotool; use coords/marks

    # Cache stream geometry so a11y/desktop-absolute coords map into the
    # ScreenCast stream (absolute pointer is stream-relative, not virtual desktop).
    _stream_geom = None       # {'size': [w,h]|None, 'position': [x,y]|None, 'at': monotonic}
    _STREAM_GEOM_TTL = 0.0    # re-check current geometry before each pointer action

    def _refresh_stream_geom(self, force=False):
        import time as _t
        now = _t.monotonic()
        g = self._stream_geom
        if (not force and g is not None
                and now - g.get('at', 0) < self._STREAM_GEOM_TTL):
            return g
        st = self._in('status', oneshot=False)
        if not isinstance(st, dict):
            return g
        self._stream_geom = {
            'size': st.get('streamSize'),
            'position': st.get('streamPosition'),
            'at': now,
        }
        return self._stream_geom

    def map_pointer(self, x, y):
        """Coordinates are pixels of the selected screenshot, never guessed desktop coordinates."""
        xf, yf = float(x), float(y)
        if not math.isfinite(xf) or not math.isfinite(yf):
            raise ValueError('Pointer coordinates must be finite')
        x, y = int(round(xf)), int(round(yf))
        geometry = self._refresh_stream_geom()
        size = geometry.get('size') if geometry else None
        if size and len(size) >= 2 and size[0] and size[1]:
            if not (0 <= x < int(size[0]) and 0 <= y < int(size[1])):
                raise ValueError(f'Pointer must be inside the selected screenshot ({size[0]}x{size[1]}); select a screen first')
        elif x < 0 or y < 0:
            raise ValueError('Screenshot coordinates cannot be negative')
        return x, y

    def move(self, x, y):
        mx, my = self.map_pointer(x, y)
        self._checked_input('move', mx, my)
    def moverel(self, dx, dy): self._checked_input('moverel', dx, dy)
    def click(self, x, y, button='left', double=False):
        mx, my = self.map_pointer(x, y)
        self._checked_input('click', mx, my, button, '2' if double else '1')
    def drag(self, x1, y1, x2, y2, dnd=False):
        a, b = self.map_pointer(x1, y1)
        c, d = self.map_pointer(x2, y2)
        self._checked_input('drag', a, b, c, d, '1' if dnd else '0')
    def _checked_input(self, verb, *args):
        self._selection_intent = None
        if verb in ('type', 'key') and any(_FOCUS_EXPECTATION):
            from desktop_accessibility import require_focus
            require_focus(*_FOCUS_EXPECTATION)
        result = self._in(verb, *args, oneshot=False)
        if (isinstance(result, dict) and (result.get('error') or result.get('ok') is False)) or (isinstance(result, str) and not result.startswith('ok')):
            raise RuntimeError(f'Wayland {verb} failed: {result}')
        return result

    def type(self, text):
        if not text.isascii():
            from desktop_accessibility import focused_text
            if focused_text() is None:
                raise RuntimeError('Unicode keystrokes are unreliable here; focus an accessible field or use paste with the application clipboard shortcut. No text was sent.')
            return verified_text_input(text, lambda: self._checked_input('paste', text, 'ctrl+v'))
        return verified_text_input(text, lambda: self._checked_input('type', text))

    def key(self, seq):
        from desktop_accessibility import focused_text, read_text_target
        selected = focused_text() if str(seq).lower() in ('ctrl+a', 'control+a') else None
        result = self._checked_input('key', seq)
        if selected is not None:
            self._selection_intent = {'id': selected['id'], 'value': selected['value']}
            deadline = time.monotonic() + .75
            while True:
                state = read_text_target(selected)
                if not state['value'] or state.get('selections') == [[0,len(state['value'])]]:
                    break
                if 'selections' not in state or state.get('selections') == [[0,0]]:
                    # Chromium can report a selection but return a zero-length
                    # range. Verify the replacement's full resulting value,
                    # rather than trusting this inconsistent selection range.
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('Select-all delivery UNVERIFIED; inspect the field before replacing text')
                time.sleep(.01)
        return result
    def scroll(self, amount): self._checked_input('scroll', amount)
    def strokes(self, *a, **k):
        raise RuntimeError(
            'strokes is only supported on the x11 backend (paint-app batch helper). '
            'On Wayland use scan/tap/drag for interactive drawing, or run with '
            'COMPUTERCTRL_BACKEND=x11 against an X display.'
        )
    def windows(self):
        from desktop_accessibility import snapshot
        return snapshot(windows_only=True)['windows']

    def activate(self, ref):
        return switchwin(ref)

    def movewin(self, *args):
        raise RuntimeError('Wayland does not expose window movement here; use a verified titlebar drag')

    def sizewin(self, *args):
        raise RuntimeError('Wayland does not expose window resizing here; use the application window controls')

    def closewin(self, *args):
        raise RuntimeError('Use inspect and the local window Close control; a keyboard shortcut may be captured by a remote desktop')

    def describe(self, *args):
        raise RuntimeError('Wayland window geometry is unavailable; inspect the active window or scan screenshot pixels')

be = X11() if BACKEND == 'x11' else Wayland()

def max_frame_age_ms():
    """0 = disabled. When set, act/scan can refuse stale stream frames."""
    try:
        return max(0, int(os.environ.get('COMPUTERCTRL_MAX_FRAME_AGE_MS') or '0'))
    except (TypeError, ValueError):
        return 0

def kill_latched():
    """True if emergency stop file is set (HUD / hud_overlay.py kill)."""
    try:
        from hud_overlay import is_killed
        return is_killed()
    except Exception:
        pass
    # Fallback path without import
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR')
    paths = []
    if xdg_rt:
        paths.append(os.path.join(xdg_rt, 'computerctrl', 'kill'))
    paths.append(os.path.join(state_dir(), 'kill'))
    for p in paths:
        try:
            with open(p) as f:
                if json.load(f).get('killed'):
                    return True
        except Exception:
            continue
    return False

def require_not_killed():
    """Return error dict if kill latch is active."""
    if not kill_latched():
        return None
    return {
        'ok': False,
        'error': 'killed',
        'message': (
            'ComputerCTRL emergency stop is active. '
            'Clear with: python3 hud_overlay.py clear'
        ),
    }

class InputBlocked(RuntimeError):
    """Raised before an input event when the kill latch or session lock blocks it."""

def ensure_input_allowed():
    """Check the kill latch and the cooperative session lock for every input event."""
    stopped = require_not_killed()
    if stopped is not None:
        raise InputBlocked(stopped['message'])
    if getattr(be, 'name', '') == 'wayland':
        from control_client import check
        check()
        return
    try:
        import session_lock
        session_id = os.environ.get('COMPUTERCTRL_SESSION_ID') or f'cli-{os.getpid()}'
        lock = session_lock.check(session_id)
        if lock.get('kind') == 'blocked':
            raise InputBlocked(lock.get('message') or 'ComputerCTRL session lock is held by another session.')
    except InputBlocked:
        raise
    except Exception:
        # The existing lock is coordination, not an availability dependency.
        pass

def guarded_move(x, y):
    ensure_input_allowed(); be.move(int(x), int(y))
    return {'at': [int(x), int(y)]}

def guarded_click(x, y, button='left', double=False):
    ensure_input_allowed(); be.click(int(x), int(y), button, double)
    return {'at': [int(x), int(y)]}

def guarded_click_here(x, y, button='left', double=False):
    ensure_input_allowed()
    if hasattr(be, 'click_here'):
        be.click_here(button, double)
    else:
        be.click(int(x), int(y), button, double)
    return {'at': [int(x), int(y)]}

def guarded_drag(x1, y1, x2, y2, dnd=False):
    ensure_input_allowed(); be.drag(int(x1), int(y1), int(x2), int(y2), dnd)
    return {'from': [int(x1), int(y1)], 'to': [int(x2), int(y2)]}

def guarded_key(sequence):
    ensure_input_allowed(); be.key(sequence)

def guarded_type(text):
    ensure_input_allowed(); be.type(text)

def require_fresh_frame(max_age_ms=None):
    """Return None if OK, or an error dict if the live frame is too old / missing.

    Only applies on Wayland when COMPUTERCTRL_MAX_FRAME_AGE_MS > 0 (or arg).
    Portal-only setups without a frame buffer skip the gate (no error).
    """
    limit = max_frame_age_ms() if max_age_ms is None else int(max_age_ms)
    if limit <= 0:
        return None
    if getattr(be, 'name', '') != 'wayland' or not hasattr(be, 'frame_meta'):
        return None
    meta = be.frame_meta()
    if not isinstance(meta, dict):
        return {'ok': False, 'error': 'frame_meta_invalid', 'detail': str(meta)}
    if meta.get('error') == 'frame_buffer_unavailable':
        return None  # stream eye not running — don't block portal workflows
    if not meta.get('hasFrame'):
        return {
            'ok': False,
            'error': 'frame_missing',
            'message': f'no live frame yet (limit {limit}ms)',
            'frame': meta,
        }
    age = meta.get('ageMs')
    if age is not None and age > limit:
        return {
            'ok': False,
            'error': 'frame_stale',
            'message': f'live frame age {age}ms exceeds {limit}ms',
            'frame': meta,
        }
    return None

def load_marks():
    try:
        with open(MARKS_CACHE) as saved:
            return json.load(saved)
    except Exception:
        return []

def find(text):
    q = (text or '').lower().strip()
    marks = load_marks()
    if len(q) == 1:
        hits = [mark for mark in marks if (mark.get('text') or '').lower() == q]
        return sorted(hits, key=lambda mark: (0 if mark.get('src') == 'icon' else 1,
                                               int(mark.get('w', 99)) * int(mark.get('h', 99))))
    hits = [mark for mark in marks if q in (mark.get('text') or '').lower()
            and not _is_ocr_junk(mark.get('text'))]
    if not hits and len(q) >= 4:
        hits = [mark for mark in marks if len(mark.get('text') or '') <= max(len(q) + 4, 16)
                and not _is_ocr_junk(mark.get('text'))
                and (q.startswith((mark.get('text') or '').lower())
                     or (mark.get('text') or '').lower().startswith(q[:4]))]
    actions = {'submit', 'confirm', 'next', 'continue', 'save', 'cancel', 'apply', 'ok'}
    if q in actions:
        tight = [mark for mark in hits if (mark.get('text') or '').lower().strip() == q
                 or mark.get('accent') or len(mark.get('text') or '') <= len(q) + 2]
        if tight: hits = tight
    return sorted(hits, key=lambda mark: (
        0 if (mark.get('role') == 'entry' or mark.get('input')) else 1,
        0 if mark.get('accent') else 1,
        0 if (mark.get('text') or '').lower().strip() == q else 1,
        -int(mark.get('conf') or 0), len(mark.get('text') or ''),
    ))

def locate(query):
    """Resolve a text query to a click point, with SUB-WORD interpolation.
    Tight menu bars OCR as one mark ("File Edit View ... Tools Help"); when the
    query is a substring, estimate its x by the character offset of the match
    across the mark's width (menu text is ~evenly spaced). Prefers a mark whose
    whole text closely equals the query (a real standalone target) over a
    substring hit. Returns {cx,cy,text,via,mark} or None.
    `mark` is the source mark when the hit is a whole-mark match (exact/match),
    so callers can prefer a11y actions via smart_click; None for sub-word hits."""
    q = (query or '').lower().strip()
    marks = load_marks()
    # A form label is not a checkbox: prefer the real/synthesized control.
    if q in {'agree', 'i agree', 'i agree to the terms', 'terms'} or q.startswith('i agree'):
        boxes = [mark for mark in marks if mark.get('role') == 'check box']
        if boxes:
            boxes.sort(key=lambda mark: (0 if mark.get('src') == 'a11y' else 1,
                                         0 if 'agree' in (mark.get('text') or '').lower() else 1))
            mark = boxes[0]
            return {'cx': mark['cx'], 'cy': mark['cy'], 'text': mark.get('text') or 'check box',
                    'via': 'a11y-checkbox' if mark.get('src') == 'a11y' else 'agree-checkbox-mark', 'mark': mark}
        for mark in agree_checkbox_marks(marks):
            return {'cx': mark['cx'], 'cy': mark['cy'], 'text': mark['text'],
                    'via': 'agree-checkbox-mark', 'mark': mark}
    entries = [mark for mark in marks if (mark.get('role') == 'entry' or mark.get('input'))
               and q and q in (mark.get('text') or '').lower()]
    if entries:
        entries.sort(key=lambda mark: (0 if (mark.get('text') or '').lower() == q else 1,
                                       -int(mark.get('conf') or 0)))
        mark = entries[0]
        return {'cx': mark['cx'], 'cy': mark['cy'], 'text': mark.get('text') or 'input',
                'via': 'labeled-input-mark', 'mark': mark}
    exact = [m for m in marks if (m.get('text') or '').lower() == q]
    if exact:
        exact.sort(key=lambda mark: (
            0 if (mark.get('role') == 'entry' or mark.get('input')) else 1,
            0 if len(q) <= 2 and mark.get('src') == 'icon' else 1,
            -int(mark.get('conf') or 0),
        ))
        m = exact[0]
        return {'cx': m['cx'], 'cy': m['cy'], 'text': m['text'], 'via': 'exact', 'mark': m}
    if len(q) == 1:
        return None
    subs = [m for m in marks if q in (m.get('text') or '').lower() and not _is_ocr_junk(m.get('text'))]
    if not subs:
        return None
    # smallest containing mark = tightest fit
    m = min(subs, key=lambda m: len(m['text']))
    t = m['text'].lower()
    if len(t) <= len(q) + 2:                       # basically the whole mark
        return {'cx': m['cx'], 'cy': m['cy'], 'text': m['text'], 'via': 'match', 'mark': m}
    idx = t.find(q) + len(q) / 2                    # center char of the match
    frac = idx / max(len(t), 1)
    hitx = m['x'] + int(frac * m['w'])
    return {'cx': hitx, 'cy': m['cy'], 'text': query, 'via': f'subword("{m["text"]}")', 'mark': None}

def scan_diff(marks):
    """Self-verification: compare this scan's text-set to the previous scan's
    and report what appeared / vanished. This is the automated 'verify' half of
    see->act->verify — after a click it tells the agent whether a dialog opened,
    a label changed, or nothing happened, with no human in the loop."""
    prev = []
    try:
        prev = [m['text'] for m in json.load(open(DIFF_CACHE))]
    except Exception:
        pass
    now = [m['text'] for m in marks]
    pc, nc = {}, {}
    for t in prev: pc[t] = pc.get(t, 0) + 1
    for t in now: nc[t] = nc.get(t, 0) + 1
    appeared = sorted(t for t in nc if nc[t] > pc.get(t, 0))
    vanished = sorted(t for t in pc if pc[t] > nc.get(t, 0))
    secure_json_dump(marks, DIFF_CACHE)
    return {'appeared': appeared, 'vanished': vanished,
            'changed': bool(appeared or vanished), 'had_prev': bool(prev)}

def wait_for(text, timeout=15, interval=0.6, window=None):
    """Poll scan until `text` appears (or timeout). Replaces blind `sleep N`
    between steps — apps open dialogs and load clips at variable latency, and a
    fixed sleep either wastes time or fires too early. Returns the first matching
    mark or None. Forces a fresh scan each tick (cache off) so it sees changes."""
    import time as _t
    deadline = _t.time() + float(timeout)
    while _t.time() < deadline:
        be.scan(DEFAULT_WAIT, window=window, cache=False)
        hits = find(text)
        if hits:
            return hits[0]
        _t.sleep(float(interval))
    return None

def track_tap(text, timeout=15, interval=0.35, button='left', double=False, window=None):
    """Rescan until a target is visible, then soft-aim click its hit area.

    Game / moving-UI helper: treats the mark's bounding box as the interactive
    object — human mode lands anywhere in that area (center-biased). Returns a
    small result dict. Does not require a prior scan.
    """
    # Faster poll in human/game loops when interval left default-ish.
    try:
        from input_style import is_human, scale_delay
        if is_human() and interval >= 0.35:
            interval = max(0.12, scale_delay(0.28))
    except Exception:
        pass
    m = wait_for(text, timeout=timeout, interval=interval, window=window)
    if not m:
        return {'ok': False, 'reason': f'timeout waiting for "{text}"'}
    via = smart_click(m, button=button, double=double)
    return {
        'ok': True,
        'text': m.get('text'),
        'id': m.get('id'),
        'via': via,
        'hitbox': {'x': m.get('x'), 'y': m.get('y'), 'w': m.get('w'), 'h': m.get('h'),
                   'cx': m.get('cx'), 'cy': m.get('cy')},
    }

def tap_verified(target, expect=None, button='left', double=False, retries=0, settle=1.0):
    """Tap by mark# or text, then CONFIRM the effect via scan --diff. If `expect`
    text doesn't appear (or, when no expect given, nothing changed at all), retry
    once. Folds see->act->verify into one self-healing step — most missed clicks
    this session were silent until the next screenshot."""
    import time as _t
    def resolve():
        if str(target).isdigit():
            return next((m for m in load_marks() if str(m['id']) == str(target)), None)
        t = locate(target)
        if not t:
            return None
        # Whole-mark hits carry the source mark so smart_click can use a11y.
        if t.get('mark') is not None:
            return t['mark']
        return {'cx': t['cx'], 'cy': t['cy'], 'text': t['text']}
    for attempt in range(retries + 1):
        m = resolve()
        if not m:
            return {'ok': False, 'reason': f'no target "{target}"'}
        # prime diff baseline, act, then re-scan and diff
        be.scan(DEFAULT_VERIFY, cache=False)
        scan_diff(load_marks())                            # baseline = current
        smart_click(m, button, double)                     # a11y action or coord
        _t.sleep(settle)
        be.scan(DEFAULT_VERIFY, cache=False)
        d = scan_diff(load_marks())
        ok = (expect.lower() in ' '.join(d['appeared']).lower()) if expect else d['changed']
        if ok:
            return {'ok': True, 'attempt': attempt + 1, 'at': [m['cx'], m['cy']], 'diff': d}
        # Only retry a genuinely MISSED click (nothing changed). If something
        # changed but not what we expected, re-clicking the same spot would hit
        # whatever the first click opened (e.g. an item in a now-open menu) —
        # report the mismatch instead of hammering.
        if d['changed']:
            return {'ok': False, 'attempt': attempt + 1, 'at': [m['cx'], m['cy']],
                    'reason': 'changed-but-unexpected', 'diff': d}
    return {'ok': False, 'attempt': retries + 1, 'at': [m['cx'], m['cy']], 'diff': d}

def play(path, loop=True, geometry='640x360', pos='380,120', title='computerctrl playback'):
    """Play a video/image on the desktop so a human (via VNC) or the agent can
    SEE the result — the missing verification step after a render. Uses ffplay
    (ships with ffmpeg); audio disabled (headless sandboxes have no audio dev)."""
    import shutil
    player = shutil.which('ffplay')
    if not player:
        print('ffplay not found (install ffmpeg)'); return False
    w, h = geometry.split('x'); left, top = pos.split(',')
    a = [player, '-an', '-left', left, '-top', top, '-x', w, '-y', h,
         '-window_title', title]
    if loop:
        a += ['-loop', '0']
    a.append(path)
    subprocess.Popen(a, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True

def timeline(trace_path, har_path=None, action_log=None):
    """Merge a computerctrl trace + (optional) BrowserCTRL HAR + (optional) UI action
    log into ONE epoch-sorted timeline, so you can see exactly which action fired
    which network request and what the screen looked like around it. This is the
    alignment substrate for flow-learning and debugging."""
    from datetime import datetime
    ev = []
    for line in open(trace_path):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        label = r.get('cmd', '?')
        detail = {k: r[k] for k in ('x', 'y', 'text', 'ref', 'n', 'label', 'artifact', 'url') if k in r}
        ev.append({'t': r.get('t', 0), 'source': r.get('tool', 'computerctrl'),
                   'kind': label, 'detail': detail})
    if har_path:
        har = json.load(open(har_path))
        for e in har.get('log', {}).get('entries', []):
            try:
                t = int(datetime.fromisoformat(e['startedDateTime'].replace('Z', '+00:00')).timestamp() * 1000)
            except Exception:
                t = 0
            req = e.get('request', {})
            ev.append({'t': t, 'source': 'network', 'kind': req.get('method', 'REQ'),
                       'detail': {'status': e.get('response', {}).get('status'),
                                  'url': (req.get('url') or '')[:100],
                                  'ms': round(e.get('time', 0))}})
    if action_log:                                    # optional BrowserCTRL teach-mode actions
        try:
            for a in json.load(open(action_log)):
                ev.append({'t': a.get('t') or a.get('ts') or 0, 'source': 'ui',
                           'kind': a.get('type', 'action'), 'detail': a})
        except Exception:
            pass
    ev.sort(key=lambda e: e['t'])
    t0 = ev[0]['t'] if ev else 0
    return {'t0': t0, 'count': len(ev),
            'events': [{'dt_ms': e['t'] - t0, **e} for e in ev]}

def set_slider(value, x=None, y=None, min_v=0, max_v=100, width=None, via='keys'):
    """Set a range input through guarded focus/key or guarded track events."""
    value, min_v, max_v = int(value), int(min_v), int(max_v)
    value = max(min_v, min(max_v, value))
    if x is not None and y is not None:
        guarded_click(x, y); time.sleep(.2)
    if via == 'track' and x is not None and y is not None and width:
        fraction = (value - min_v) / max(max_v - min_v, 1)
        tx = int(int(x) - int(width) / 2 + fraction * int(width))
        guarded_click(tx, y); time.sleep(.15)
        return {'ok': True, 'via': 'track', 'value': value, 'at': [tx, int(y)]}
    guarded_key('Home'); time.sleep(.05)
    for index in range(value - min_v):
        guarded_key('Right')
        if index and index % 10 == 0: time.sleep(.02)
    return {'ok': True, 'via': 'keys', 'value': value, 'steps': value - min_v}

def fill(label, text, dx=0, dy=18):
    """Focus a grounded entry and replace its value; never append by default."""
    if BACKEND == 'wayland':
        from desktop_accessibility import snapshot, read_text_target
        view = snapshot()
        controls = view['controls']
        native = [c for c in controls if c['name'].casefold() == label.casefold()
                  and c['role'] in ('text', 'entry') and c['enabled']]
        if len(native) > 1:
            raise RuntimeError('More than one field has that name; inspect and choose a unique target')
        if native:
            ensure_input_allowed()
            status = be._in('status')
            if not isinstance(status, dict) or not status.get('inputAuthorised') or status.get('killed'):
                raise RuntimeError('Start screen access before filling desktop controls')
            field = native[0]
            be._checked_input('ui_interact', field['id'], field['name'], field['role'], 'focus')
            current = read_text_target(field)  # Confirm this exact field actually acquired focus.
            if current['value'] == text:
                print(f'field {label!r} already has the requested value; delivery verified')
                return
            global _FOCUS_EXPECTATION
            previous = _FOCUS_EXPECTATION
            active = next((w for w in view['windows'] if w['active']), None)
            _FOCUS_EXPECTATION = (previous[0] or (active['name'] if active else None), field['name'])
            try:
                guarded_key('ctrl+a')
                if text:
                    guarded_type(text)
                else:
                    verified_text_input('', lambda: guarded_key('BackSpace'))
            finally:
                _FOCUS_EXPECTATION = previous
            print(f'filled {label!r} via accessibility; {redact_value(text)}')
            return
    q = (label or '').lower().strip()
    entries = [mark for mark in load_marks() if (mark.get('role') == 'entry' or mark.get('input'))
               and q and q in (mark.get('text') or '').lower()]
    if entries:
        entries.sort(key=lambda mark: (0 if (mark.get('text') or '').lower() == q else 1,
                                       -int(mark.get('conf') or 0)))
        field = entries[0]
        validate_visual_target(field)
        try:
            from input_style import soft_aim
            tx, ty = soft_aim(mark=field)
        except Exception:
            tx, ty = int(field['cx']), int(field['cy'])
        via = f"entry-{field.get('layout', 'mark')}"
    else:
        if BACKEND == 'wayland':
            raise RuntimeError('No accessible or grounded entry found; inspect the field or run scan --thorough first')
        ms = find(label)
        if not ms:
            print(f'no label matching "{label}" (run scan first)'); sys.exit(1)
        m = ms[0]
        # Horizontal srcdoc labels are common; retain below-label fallback for
        # stacked forms when a vision entry box was unavailable.
        right_x, right_y = int(m['x']) + int(m['w']) + max(18, int(m['w']) // 2) + int(dx), int(m['cy'])
        below_x, below_y = int(m['cx']) + int(dx), int(m['y']) + int(m['h']) + int(dy)
        if len((m.get('text') or '').split()) <= 3 and int(m.get('w') or 0) < 160:
            tx, ty, via = right_x, right_y, 'offset-right'
        else:
            tx, ty, via = below_x, below_y, 'offset-below'
    guarded_click(tx, ty)
    time.sleep(.35)
    guarded_key('ctrl+a')
    time.sleep(.05)
    guarded_type(text)
    shown = f'"{text}"' if echo_values() else redact_value(text)
    print(f'filled "{label}" (@ {tx},{ty} via {via}) <- {shown}')

def paste(text, shortcut="ctrl+v"):
    """Type arbitrary text via the clipboard (wl-copy/xclip + Ctrl+V) instead of
    synthesizing per-character keystrokes. Handles unicode, punctuation, emoji,
    long strings, and non-US layouts — everything the keycode map can't. The
    robust default for entering text. Leaves content on the system clipboard
    (inherent to the technique). Never echoes the value unless
    COMPUTERCTRL_ECHO_VALUES=1."""
    import shutil
    ensure_input_allowed()
    if BACKEND == 'wayland':
        verified_text_input(text, lambda: be._checked_input('paste', text, shortcut))
        return f'pasted {len(text)} chars; delivery verified' + (f': {text!r}' if echo_values() else '')
    if shutil.which('wl-copy'):
        command = ['wl-copy', '--type', 'text/plain;charset=utf-8']
    elif shutil.which('xclip'):
        command = ['xclip', '-selection', 'clipboard']
    else:
        be.type(text)
        if echo_values():
            return f'typed (no clipboard tool; fell back to keystrokes): {text!r}'
        return f'typed {len(text)} chars (no clipboard tool; fell back to keystrokes)'
    def deliver():
        # wl-copy forks its selection owner before returning. Waiting for its
        # setup avoids an arbitrary delay and catches clipboard errors.
        result = subprocess.run(command, input=text.encode(), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=5)
        if result.returncode:
            raise RuntimeError('Clipboard ownership failed; input was not pasted')
        guarded_key(shortcut)
    if BACKEND == 'wayland':
        verified_text_input(text, deliver)
    else:
        deliver()
    if echo_values():
        return f'pasted {len(text)} chars: {text!r}'
    return f'pasted {len(text)} chars'

def expected_text_value(before, inserted):
    """Compute insertion/replacement when the accessible caret is available."""
    value, caret = before['value'], before.get('caret')
    selections = before.get('selections', [])
    if len(selections) > 1:
        return None
    start, end = selections[0] if selections else (caret, caret)
    if selections and start == end and value:
        return None
    if not (isinstance(start, int) and isinstance(end, int) and 0 <= start <= end <= len(value)):
        return None
    return value[:start] + inserted + value[end:]


def verified_text_input(text, perform):
    """Use exact focused-field readback when available; OCR is the fallback.

    Never re-send input on a verification failure. Unicode/punctuation can be
    delivered correctly even when OCR cannot recognize them.
    """
    from desktop_accessibility import focused_text, read_text_target
    before = focused_text()
    if before is None:
        from visual_readback import verify
        return verify(be, text, perform, state_dir())
    expected = expected_text_value(before, text)
    intent = getattr(be, '_selection_intent', None)
    be._selection_intent = None
    if isinstance(intent, dict) and intent.get('id') == before['id']:
        if intent['value'] != before['value']:
            raise RuntimeError('Field changed after select-all; inspect before replacing text')
        expected = text
    perform()
    deadline = time.monotonic() + 3
    while True:
        try:
            after = read_text_target(before)
            matches = after['value'] == expected if expected is not None else (after['value'] == '' if text == '' else text in after['value'])
            if matches and (expected is not None or after['value'] != before['value']):
                return {'verified': True, 'via': 'accessibility-readback'}
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError('input delivery UNVERIFIED: focused field did not confirm new text; do not retry blindly')
        time.sleep(.05)


def screen_text():
    """Read pixels, not terminal buffers. Keep private verification evidence."""
    path = os.environ.get('COMPUTERCTRL_VERIFY_PATH') or os.path.join(state_dir(), 'verify.png')
    if not be.screenshot(path):
        raise RuntimeError('input verification failed: screenshot unavailable')
    result = sh('tesseract', path, 'stdout', '--psm', '11')
    if result.returncode:
        raise RuntimeError('input verification failed: OCR unavailable')
    return ''.join(result.stdout.split()).casefold()


def verify_screen_text(expected, before=None, timeout=5):
    needle = ''.join(expected.split()).casefold()
    if not needle:
        raise RuntimeError('input verification failed: text has no visible characters')
    deadline = time.monotonic() + timeout
    while True:
        observed = screen_text()
        if needle in observed and (before is None or observed.count(needle) > before.count(needle)):
            return {'verified': True, 'via': 'screenshot-ocr'}
        if time.monotonic() >= deadline:
            raise RuntimeError('input delivery UNVERIFIED: expected new text absent from screenshot OCR; input may have arrived; do not retry blindly')
        time.sleep(.15)


def terminal(command, title='ComputerCTRL terminal', timeout=15):
    """Launch a separate Ptyxis instance and wait for its title in pixels."""
    ensure_input_allowed()
    if not command:
        command = [os.environ.get('SHELL', '/bin/bash')]
    proc = subprocess.Popen(['ptyxis', '--standalone', '--new-window',
                             '--title=' + title, '--', *command],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    try:
        verified = verify_screen_text(title, timeout=timeout)
    except Exception as exc:
        raise RuntimeError(f'terminal pid={proc.pid} launched but title unverified: {exc}') from exc
    return {'pid': proc.pid, 'title': title, **verified}


def switchwin(title):
    """Activate a unique window and verify actual focus, not visible title text."""
    ensure_input_allowed()
    if getattr(be, 'name', '') == 'x11':
        window = be.activate(title)
        actual = sh('xdotool', 'getactivewindow')
        if not window or actual.returncode or actual.stdout.strip() != str(window):
            raise RuntimeError('Requested X11 window did not become active')
        return {'via': 'x11-activate', 'id': window, 'verified': True}
    status = be._in('status')
    if not isinstance(status, dict) or not status.get('inputAuthorised') or status.get('killed'):
        raise RuntimeError('Start screen access before switching windows')
    return be._checked_input('focus_window', title)


def cursorpos():
    """Where is the pointer? Wayland can't be queried, so the daemon tracks the
    last commanded position; X11 asks xdotool."""
    if getattr(be, 'name', '') == 'wayland':
        r = be._in('cursorpos')
        return r if isinstance(r, dict) else {'error': 'no daemon'}
    out = sh('xdotool', 'getmouselocation', '--shell').stdout
    d = dict(l.split('=', 1) for l in out.strip().splitlines() if '=' in l)
    return {'x': int(d.get('X', 0)), 'y': int(d.get('Y', 0))}

p = argparse.ArgumentParser(
    description='OS computer-use harness (screenshot, ground, act).',
    epilog=(
        'State defaults to $XDG_STATE_HOME/computerctrl/ (override with '
        'COMPUTERCTRL_STATE_DIR). Wayland socket: $XDG_RUNTIME_DIR/computerctrl/. '
        'DANGEROUS: COMPUTERCTRL_ECHO_VALUES=1 restores printing of typed/pasted '
        'secrets in stdout and COMPUTERCTRL_TRACE — leave unset in production.'
    ),
    formatter_class=argparse.RawDescriptionHelpFormatter,
)
sub = p.add_subparsers(dest='cmd', required=True)
def add(name, *args):
    sp = sub.add_parser(name)
    for a in args: sp.add_argument(a)
    return sp
ss = add('screenshot', 'out'); ss.add_argument('--grid', action='store_true'); ss.add_argument('--region', default=None)
fr = add('frame'); fr.add_argument('out', nargs='?', default=None); fr.add_argument('--meta', action='store_true', help='print frame buffer metadata only')
fr.add_argument('--format', choices=['png', 'jpeg'], default='png', help='output image encoding')
fr.add_argument('--max-width', type=int, default=None, help='optional downscale width (320-4096) for smaller payloads')
pt = sub.add_parser(
    'paste',
    help='Paste text via clipboard + Ctrl+V',
    description=(
        'Paste text via the system clipboard (wl-copy/xclip) then Ctrl+V. '
        'WARNING: the technique leaves the content on the system clipboard until '
        'something else overwrites it. Typed value is never echoed unless '
        'COMPUTERCTRL_ECHO_VALUES=1.'
    ),
)
pt.add_argument('text')
pt.add_argument('--key', default='ctrl+v', help='paste chord; terminals usually need ctrl+shift+v')
add('focus', 'title')
tr = sub.add_parser('terminal'); tr.add_argument('--title', default='ComputerCTRL terminal'); tr.add_argument('command', nargs=argparse.REMAINDER)
add('switchwin', 'title'); sub.add_parser('cursorpos'); sub.add_parser('status')
sub.add_parser('screens', help='List only the screen sources approved in this session')
select = sub.add_parser('select-screen', help='Choose an approved screen for capture and pointer coordinates')
select.add_argument('index', type=int)
ctl = sub.add_parser('control', help='Manage agent ownership independently of screen permission')
ctl.add_argument('operation', choices=['claim', 'renew', 'release', 'status', 'revoke'])
ctl.add_argument('--label'); ctl.add_argument('--ttl', type=float, default=60)
ctl.add_argument('--lease-id', help='Exact public lease ID to revoke from the local operator UI')
sub.add_parser('recover-capture', help='Reopen the approved capture stream without requesting new permission')
around = sub.add_parser('surroundings', help='Fresh crop, invisible change grid and nearby OCR text; does not send input')
around.add_argument('out'); around.add_argument('--x',type=int); around.add_argument('--y',type=int)
around.add_argument('--width',type=int,default=480); around.add_argument('--height',type=int,default=320)
around.add_argument('--no-ocr',action='store_true')
around.add_argument('--wait-text',help='Observe until nearby OCR text matches; no input is repeated')
around.add_argument('--timeout',type=float,default=3)
accessibility_parser = sub.add_parser('accessibility', help='Check desktop accessibility support')
accessibility_parser.add_argument('--enable', action='store_true', help='Enable the accessibility bridge; does not start a screen reader or restart apps')
for artifact_verb in ('artifact', 'wait-artifact'):
    ap = sub.add_parser(artifact_verb, help='Read-only export evidence; no file contents returned')
    ap.add_argument('path'); ap.add_argument('--format', choices=['file', 'png', 'json', 'zip'], default='file')
    if artifact_verb == 'wait-artifact':
        ap.add_argument('--changed-since'); ap.add_argument('--timeout', type=float, default=10)
        ap.add_argument('--stable-for', type=float, default=.5)
mv = add('move','x','y'); mv.add_argument('--human', action='store_true', help='Bezier/min-jerk guarded pointer path')
add('moverel','dx','dy')
c = add('click','x','y'); c.add_argument('--button', default='left'); c.add_argument('--double', action='store_true')
c.add_argument('--human', action='store_true', help='Humanized guarded pointer path + hover')
c.add_argument('--hover-ms', type=int, default=None, help='Dwell before mouse-down; also enables --human')
dg = add('drag','x1','y1','x2','y2'); dg.add_argument('--dnd', action='store_true'); dg.add_argument('--human', action='store_true')
ty = sub.add_parser('type', help='Type text into the focused control (value not echoed unless COMPUTERCTRL_ECHO_VALUES=1)')
ty.add_argument('text')
ky = add('key','seq'); ky.add_argument('--expect', help='verify visible text after the key')
add('scroll','amount'); sub.add_parser('size')
sub.add_parser('windows'); add('activate','ref'); add('movewin','ref','x','y'); add('sizewin','ref','w','h'); add('closewin','ref'); add('describe','x','y')
sc = add('scan'); sc.add_argument('out', nargs='?', default=DEFAULT_SCAN); sc.add_argument('--diff', action='store_true'); sc.add_argument('--grid', action='store_true'); sc.add_argument('--icons', action='store_true'); sc.add_argument('--window', default=None); sc.add_argument('--no-cache', dest='cache', action='store_false')
sc.add_argument('--thorough', action='store_true', help='Run the slower multi-pass OCR and form/icon heuristics')
sc.add_argument('--region', help='Restrict OCR to screenshot pixels x,y,width,height; targets remain screenshot-relative')
ins = sub.add_parser('inspect', help='List windows and semantic controls in the active or selected window')
ins.add_argument('--window'); ins.add_argument('--include-text', action='store_true')
wt = sub.add_parser('wait-text', help='Wait for text in one exact accessible window without repeating input')
wt.add_argument('text'); wt.add_argument('--window', required=True); wt.add_argument('--timeout', type=float, default=5)
act = sub.add_parser('interact', help='Act on a semantic target from inspect, verifying its identity first')
act.add_argument('target'); act.add_argument('--name', required=True); act.add_argument('--role', required=True)
act.add_argument('--action', default='click', choices=['click','press','activate','toggle','focus','doDefault','jump'])
gr = add('grid', 'out'); gr.add_argument('--major', type=int, default=100)
add('find','text')
tp = add('tap','n'); tp.add_argument('--button', default='left'); tp.add_argument('--double', action='store_true'); tp.add_argument('--expect', default=None)
tp.add_argument('--human', action='store_true', help='Humanized guarded pointer path + hover')
tp.add_argument('--hover-ms', type=int, default=None, help='Dwell before mouse-down; also enables --human')
fl = sub.add_parser('fill', help='Fill a field by label (typed value not echoed unless COMPUTERCTRL_ECHO_VALUES=1)')
fl.add_argument('label'); fl.add_argument('text'); fl.add_argument('--dx', type=int, default=0); fl.add_argument('--dy', type=int, default=18)
for guarded_parser in (ty, pt, ky, fl):
    guarded_parser.add_argument('--expect-window', help='Refuse input unless this exact window is active')
    guarded_parser.add_argument('--expect-field', help='Refuse input unless this exact control name has focus')
sl = sub.add_parser('slider', help='Set an HTML range input through keys or a track point')
sl.add_argument('value', type=int); sl.add_argument('--x', type=int, default=None); sl.add_argument('--y', type=int, default=None)
sl.add_argument('--min', dest='min_v', type=int, default=0); sl.add_argument('--max', dest='max_v', type=int, default=100)
sl.add_argument('--width', type=int, default=None); sl.add_argument('--via', choices=['keys', 'track'], default='keys')
st = add('strokes','plan','ox','oy'); st.add_argument('--colors', default=None)
wf = add('wait_for','text'); wf.add_argument('--timeout', type=float, default=15); wf.add_argument('--window', default=None)
tt = add('track_tap', 'text'); tt.add_argument('--timeout', type=float, default=15); tt.add_argument('--window', default=None); tt.add_argument('--button', default='left'); tt.add_argument('--double', action='store_true')
pl = add('play','path'); pl.add_argument('--no-loop', dest='loop', action='store_false'); pl.add_argument('--geometry', default='640x360'); pl.add_argument('--pos', default='380,120')
tl = add('timeline','trace'); tl.add_argument('--har', default=None); tl.add_argument('--actions', default=None)
def main(argv=None):
    """CLI entry point (also used by `pip install -e .` console script)."""
    args = p.parse_args(argv)
    global _FOCUS_EXPECTATION, _HUMANIZE_OVERRIDE, _HOVER_MS_OVERRIDE
    _HUMANIZE_OVERRIDE = _HOVER_MS_OVERRIDE = None
    _FOCUS_EXPECTATION = (getattr(args, 'expect_window', None), getattr(args, 'expect_field', None))
    if any(_FOCUS_EXPECTATION):
        from desktop_accessibility import require_focus
        require_focus(*_FOCUS_EXPECTATION)

    if getattr(args, 'human', False):
        set_humanize(True, hover_ms=getattr(args, 'hover_ms', None))
    elif getattr(args, 'hover_ms', None) is not None:
        set_humanize(True, hover_ms=args.hover_ms)

    # Stamp every issued command into the trace (issue-time is the alignment anchor;
    # robust to branches that sys.exit before returning).
    if getattr(args, 'cmd', None) and args.cmd != 'timeline':
        _ev = {'cmd': args.cmd}
        for _k in ('x', 'y', 'text', 'ref', 'n', 'label', 'path', 'url', 'out', 'seq'):
            if hasattr(args, _k):
                _ev[_k if _k != 'out' else 'artifact'] = getattr(args, _k)
        trace_event(_ev)

    if args.cmd == 'screenshot':
        ok = be.screenshot(args.out)
        if ok and getattr(args, 'region', None):        # crop to x,y,w,h
            try:
                x, y, w, h = (int(v) for v in args.region.split(','))
                sh('convert', args.out, '-crop', f'{w}x{h}+{x}+{y}', '+repage', args.out)
            except Exception as e:
                sys.stderr.write(f'region crop failed: {e}\n')
        if ok and getattr(args, 'grid', False): grid_overlay(args.out, args.out)
        print('OK' if ok else 'FAIL')
    elif args.cmd == 'frame':
        if getattr(args, 'meta', False) or not args.out:
            if getattr(be, 'name', '') == 'wayland' and hasattr(be, 'frame_meta'):
                print(json.dumps(be.frame_meta()))
            else:
                print(json.dumps({'hasFrame': False, 'error': 'not_wayland_or_unsupported'}))
        else:
            if getattr(be, 'name', '') != 'wayland' or not hasattr(be, 'grab_frame'):
                print(json.dumps({'ok': False, 'error': 'frame_requires_wayland_daemon'}))
                return 2
            r = be.grab_frame(
                args.out,
                image_format=getattr(args, 'format', 'png'),
                max_width=getattr(args, 'max_width', None),
            )
            print(json.dumps(r))
            return 0 if r.get('ok') else 2
    elif args.cmd == 'paste': print(paste(args.text, shortcut=args.key))
    elif args.cmd in ('switchwin', 'focus'):
        ensure_input_allowed()
        result = switchwin(args.title)
        print(json.dumps(result))
        return 2 if result.get('error') else 0
    elif args.cmd == 'terminal':
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        print(json.dumps(terminal(command, title=args.title)))
    elif args.cmd == 'cursorpos': print(json.dumps(cursorpos()))
    elif args.cmd == 'surroundings':
        if BACKEND != 'wayland': raise RuntimeError('Surroundings currently requires the approved Wayland capture stream')
        from pointer_surroundings import observer
        result=observer.observe(be,args.out,args.x,args.y,args.width,args.height,not args.no_ocr,
                                lambda path:_ocr_one_pass(path,scale=1,conf_min=45),args.wait_text,args.timeout)
        print(json.dumps(result))
    elif args.cmd == 'accessibility':
        from accessibility_health import status
        result = status(enable=args.enable)
        print(json.dumps(result))
        return 0 if result.get('available') and (not args.enable or result.get('enabled')) else 2
    elif args.cmd in ('artifact', 'wait-artifact'):
        from artifact_check import inspect_artifact, wait_artifact
        result = inspect_artifact(args.path, args.format) if args.cmd == 'artifact' else wait_artifact(
            args.path, args.changed_since, args.timeout, args.stable_for, args.format)
        print(json.dumps(result))
    elif args.cmd == 'control':
        import control_client
        if args.operation == 'claim': result = control_client.claim(args.label, args.ttl)
        elif args.operation == 'release': result = control_client.release()
        elif args.operation == 'revoke':
            control_client.cancel(args.lease_id)
            result = {'releaseRequested': True}
        else: result = control_client.request(['control_' + args.operation])
        print(json.dumps(result))
    elif args.cmd == 'recover-capture':
        ensure_input_allowed()
        print(json.dumps(be._checked_input('recover_capture')))
    elif args.cmd in ('screens', 'select-screen'):
        if BACKEND != 'wayland':
            raise RuntimeError('Screen selection is currently provided by the Wayland portal backend')
        status = be._in('status')
        if not isinstance(status, dict) or not (status.get('inputSession') or status.get('portalSession')):
            raise RuntimeError('Start screen access before listing or selecting shared screens')
        if args.cmd == 'select-screen':
            ensure_input_allowed()
        result = be._in('screens') if args.cmd == 'screens' else be._in('select_screen', args.index)
        if not isinstance(result, dict) or result.get('error'):
            raise RuntimeError(f'Screen operation failed: {result}')
        be._stream_geom = None
        print(json.dumps(result))
    elif args.cmd == 'status':
        if getattr(be, 'name', '') == 'wayland':
            # oneshot disabled for status — never hangs on portal Start
            st = be._in('status')
            if not isinstance(st, dict):
                st = {'raw': str(st)}
            st.setdefault('daemonAlive', False)
            st.setdefault('portalSession', False)
            st.setdefault('inputAuthorised', False)
            st.setdefault('deliveryVerified', False)
            st.setdefault('backend', 'wayland')
            st.setdefault('socket', getattr(be, 'SOCK', DEFAULT_WL_SOCK))
        else:
            st = {'backend': 'x11', 'alive': True, 'session': True, 'consentRequired': False}
        try:
            import session_lock
            sid = os.environ.get('COMPUTERCTRL_SESSION_ID') or f'cli-{os.getpid()}'
            st['sessionLock'] = session_lock.check(sid)
            if st.get('error') == 'daemon_not_running':
                lock = st['sessionLock'].get('lock') or {}
                if lock.get('holder') == 'wayland-daemon' and st['sessionLock'].get('kind') != 'free':
                    st['daemonAlive'] = True
                    st['error'] = 'daemon_starting_or_unreachable'
                    st['inputAuthorised'] = False
            st['sessionId'] = sid
            if st.get('control', {}).get('supported'):
                st['daemonLock'] = st.pop('sessionLock')
                st['inputReady'] = bool(st.get('inputAuthorised') and st['control']['heldByCaller']
                                        and not st.get('killed') and not st.get('captureRecoveryRequired'))
        except Exception as e:
            st['sessionLock'] = {'kind': 'error', 'message': str(e)}
        try:
            from input_style import humanize_info
            st.setdefault('inputStyle', humanize_info())
        except Exception as e:
            st.setdefault('inputStyle', {'error': str(e)})
        st['killed'] = kill_latched()
        try:
            from hud_overlay import kill_chord_label, kill_path
            st['killChord'] = kill_chord_label()
            st['killPath'] = kill_path()
        except Exception:
            pass
        st['pointerHumanize'] = {
            'enabled': humanize_wanted(),
            'teleportDefault': not humanize_wanted(),
        }
        print(json.dumps(st))
    elif args.cmd == 'grid':
        be.screenshot(args.out)
        print('OK' if grid_overlay(args.out, args.out, args.major) else 'FAIL')
    elif args.cmd == 'size': print(be.size())
    elif args.cmd == 'move':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        result = pointer_move(args.x, args.y)
        if humanize_wanted(): print('moved human ' + json.dumps(result))
    elif args.cmd == 'moverel':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        be.moverel(args.dx, args.dy)
    elif args.cmd == 'click':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        gate = require_fresh_frame()
        if gate is not None:
            print(json.dumps(gate)); return 3
        if humanize_wanted():
            result = guarded_raw_click(args.x, args.y, args.button, args.double)
            print('clicked human ' + json.dumps(result))
        else:
            try:
                from input_style import soft_aim
                ax, ay = soft_aim(cx=args.x, cy=args.y)
            except Exception:
                ax, ay = int(args.x), int(args.y)
            result = guarded_raw_click(ax, ay, args.button, args.double)
            print('clicked' if (ax, ay) == (int(args.x), int(args.y)) else f'clicked soft@({ax},{ay})')
    elif args.cmd == 'drag':
        if humanize_wanted(): human_drag_to(args.x1, args.y1, args.x2, args.y2, getattr(args, 'dnd', False))
        else: guarded_drag(args.x1, args.y1, args.x2, args.y2, getattr(args, 'dnd', False))
        print('dragged')
    elif args.cmd == 'type':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        try:
            guarded_type(args.text)
        except RuntimeError as exc:
            print(json.dumps({'ok': False, 'error': str(exc)})); return 2
        if echo_values():
            print(f'typed {len(args.text)} chars: {args.text!r}')
        else:
            print(f'typed {len(args.text)} chars' + ('; delivery verified' if BACKEND == 'wayland' else ''))
    elif args.cmd == 'key':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        try:
            guarded_key(args.seq)
            if args.expect:
                verify_screen_text(args.expect)
        except RuntimeError as exc:
            print(json.dumps({'ok': False, 'error': str(exc)})); return 2
        print('key verified' if args.expect else 'key sent; delivery not verified')
    elif args.cmd == 'scroll':
        kg = require_not_killed()
        if kg is not None:
            print(json.dumps(kg)); return 4
        ensure_input_allowed(); be.scroll(args.amount); print('scrolled')
    elif args.cmd == 'inspect':
        from desktop_accessibility import snapshot
        print(json.dumps(snapshot(window=args.window, include_text=args.include_text), indent=1))
    elif args.cmd == 'wait-text':
        from desktop_accessibility import wait_text
        if not .05 <= args.timeout <= 120:
            raise ValueError('Timeout must be between 0.05 and 120 seconds')
        print(json.dumps(wait_text(args.text, args.window, args.timeout)))
    elif args.cmd == 'interact':
        ensure_input_allowed()
        if BACKEND == 'wayland':
            status = be._in('status')
            if not isinstance(status, dict) or not status.get('inputAuthorised') or status.get('killed'):
                raise RuntimeError('Start screen access before interacting with desktop controls')
            result = be._checked_input('ui_interact', args.target, args.name, args.role, args.action)
        else:
            from desktop_accessibility import interact
            result = interact(args.target, args.name, args.role, args.action)
        print(json.dumps(result))
    elif args.cmd == 'windows': print(json.dumps(be.windows(), indent=1))
    elif args.cmd == 'activate': print('activated', be.activate(args.ref))
    elif args.cmd == 'movewin': print('moved', be.movewin(args.ref, args.x, args.y))
    elif args.cmd == 'sizewin': print('sized', be.sizewin(args.ref, args.w, args.h))
    elif args.cmd == 'closewin': print('closed', be.closewin(args.ref))
    elif args.cmd == 'describe': print(json.dumps(be.describe(args.x, args.y), indent=1))
    elif args.cmd == 'scan':
        # Observe is allowed while killed (user can still see); only note in status.
        # Optional stale-frame gate for game loops (COMPUTERCTRL_MAX_FRAME_AGE_MS).
        gate = require_fresh_frame()
        if gate is not None:
            print(json.dumps(gate))
            return 3
        marks, out = be.scan(args.out, window=args.window, cache=args.cache, icons=args.icons,
                             thorough=args.thorough, region=args.region)
        if getattr(args, 'grid', False): grid_overlay(out, out)
        print(f'{len(marks)} marks -> {out}')
        if args.diff:
            d = scan_diff(marks)
            print('DIFF ' + json.dumps(d))
        print(json.dumps([{'id':m['id'],'text':m['text'],'cx':m['cx'],'cy':m['cy'],'src':m['src']} for m in marks], indent=1))
    elif args.cmd == 'find':
        print(json.dumps([{k:v for k,v in mark.items() if k != 'guard'} for mark in find(args.text)], indent=1))
    elif args.cmd == 'tap':
        if str(args.n).isdigit():                       # tap by mark number
            if args.expect is not None:
                r = tap_verified(args.n, expect=args.expect, button=args.button, double=args.double)
                print('tap ' + json.dumps(r)); sys.exit(0 if r['ok'] else 2)
            m = next((x for x in load_marks() if str(x['id']) == str(args.n)), None)
            if not m:
                print(f'no mark #{args.n} (run scan first)'); sys.exit(1)
            via = smart_click(m, args.button, args.double)
            print(f'tapped #{m["id"]} "{m["text"]}" @ {m["cx"]},{m["cy"]} via {via}')
        else:                                           # tap by text (with sub-word interpolation)
            if args.expect is not None:
                r = tap_verified(args.n, expect=args.expect, button=args.button, double=args.double)
                print('tap ' + json.dumps(r)); sys.exit(0 if r['ok'] else 2)
            t = locate(args.n)
            if not t:
                print(f'no target matching "{args.n}" (run scan first)'); sys.exit(1)
            # Same smart_click path as mark-index tap when we have a whole mark
            # (a11y action when available); sub-word hits stay coordinate clicks.
            if t.get('mark') is not None:
                via = smart_click(t['mark'], args.button, args.double)
                print(f'tapped "{t["text"]}" @ {t["cx"]},{t["cy"]} via {via} ({t["via"]})')
            else:
                try:
                    from input_style import soft_aim
                    ax, ay = soft_aim(cx=t['cx'], cy=t['cy'])
                except Exception:
                    ax, ay = t['cx'], t['cy']
                pointer_click(ax, ay, args.button, args.double)
                print(f'tapped "{t["text"]}" @ {ax},{ay} via {t["via"]}')
    elif args.cmd == 'fill':
        fill(args.label, args.text, args.dx, args.dy)
    elif args.cmd == 'slider':
        print(json.dumps(set_slider(args.value, args.x, args.y, args.min_v, args.max_v, args.width, args.via)))
    elif args.cmd == 'strokes':
        if getattr(be, 'name', '') != 'x11':
            print(json.dumps({
                'ok': False,
                'error': 'strokes_unsupported_backend',
                'backend': getattr(be, 'name', '?'),
                'message': (
                    'strokes is an X11-only paint-app helper. '
                    'Use COMPUTERCTRL_BACKEND=x11 or interactive drag on Wayland.'
                ),
            }))
            return 2
        try:
            cs = args.colors.split(',') if args.colors else None
            n = be.strokes(args.plan, args.ox, args.oy, cs)
            print(f'executed {n} strokes')
        except (AttributeError, RuntimeError) as e:
            print(json.dumps({'ok': False, 'error': 'strokes_failed', 'message': str(e)}))
            return 2
    elif args.cmd == 'wait_for':
        m = wait_for(args.text, timeout=args.timeout, window=args.window)
        if m:
            print(json.dumps(m)); sys.exit(0)
        print(f'timeout: "{args.text}" not found in {args.timeout}s'); sys.exit(2)
    elif args.cmd == 'track_tap':
        r = track_tap(
            args.text,
            timeout=args.timeout,
            window=args.window,
            button=args.button,
            double=args.double,
        )
        print(json.dumps(r))
        return 0 if r.get('ok') else 2
    elif args.cmd == 'play':
        print('playing' if play(args.path, loop=args.loop, geometry=args.geometry, pos=args.pos) else 'FAIL')
    elif args.cmd == 'timeline':
        print(json.dumps(timeline(args.trace, args.har, args.actions), indent=1))

    return 0

if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}))
        raise SystemExit(2) from exc
