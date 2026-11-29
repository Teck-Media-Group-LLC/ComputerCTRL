#!/usr/bin/env python3
"""computerctrl — OS Computer Use harness. The desktop analog of BrowserCTRL: an
agent-drivable see/act loop over a real display. Three backends behind one CLI,
selected by environment:

  x11    : import (screenshot) + xdotool (input). Works on any X display,
           incl. an isolated Xvfb sandbox. No consent gating.
  wayland: XDG Screenshot + RemoteDesktop portals (one consent/session via the
           wayland_input.py daemon). Validated on real GNOME/Fedora.
  macos  : screencapture + Quartz CGEvent input + AXUIElement grounding.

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
import os, sys, subprocess, json, re, argparse, stat

def detect_backend():
    explicit = os.environ.get('COMPUTERCTRL_BACKEND') or os.environ.get('OSCU_BACKEND')
    if explicit:
        return explicit.strip().lower()
    if sys.platform == 'darwin':
        return 'macos'
    if os.environ.get('WAYLAND_DISPLAY') and not os.environ.get('DISPLAY', '').startswith(':9'):
        return 'wayland'
    return 'x11'

BACKEND = detect_backend()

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
    if sys.platform == 'darwin':
        return os.path.join(
            os.path.expanduser('~/Library/Application Support'), 'computerctrl'
        )
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')

def runtime_dir():
    """Ephemeral control-plane paths (socket). Falls back to state_dir()."""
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

def _read_sig():
    try:
        return open(SIG_CACHE).read().strip()
    except Exception:
        return None

def _write_sig(sig):
    try:
        secure_write(SIG_CACHE, sig or '')
    except Exception:
        pass

def sh(*a):
    try:
        return subprocess.run(a, capture_output=True, text=True)
    except FileNotFoundError as error:
        # Optional enrichers (Tesseract/ImageMagick/ffmpeg) must degrade to the
        # native screenshot + accessibility path instead of crashing the CLI.
        return subprocess.CompletedProcess(a, 127, '', str(error))

def imagemagick_command():
    """ImageMagick 7 prefers ``magick``; Linux/Fedora often exposes ``convert``."""
    import shutil
    return shutil.which('magick') or shutil.which('convert')

def image_convert(*a):
    command = imagemagick_command()
    if not command:
        return subprocess.CompletedProcess(['imagemagick'], 127, '', 'ImageMagick not found')
    return sh(command, *a)

def image_identify(*a):
    import shutil
    magick = shutil.which('magick')
    if magick:
        return sh(magick, 'identify', *a)
    identify = shutil.which('identify')
    if identify:
        return sh(identify, *a)
    return subprocess.CompletedProcess(['identify'], 127, '', 'ImageMagick identify not found')

def image_signature(path):
    """Exact pixel signature when ImageMagick exists; file hash fallback."""
    import hashlib
    result = image_identify('-quiet', '-format', '%#', path)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    try:
        digest = hashlib.sha256()
        with open(path, 'rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return ''

def image_dimensions(path):
    """Read PNG dimensions directly, with ImageMagick/sips fallbacks."""
    import struct
    try:
        with open(path, 'rb') as stream:
            header = stream.read(24)
        if header[:8] == b'\x89PNG\r\n\x1a\n' and len(header) == 24:
            return struct.unpack('>II', header[16:24])
    except OSError:
        pass
    result = image_identify('-quiet', '-format', '%w %h', path)
    parts = result.stdout.split()
    if len(parts) == 2:
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            pass
    if sys.platform == 'darwin':
        result = sh('/usr/bin/sips', '-g', 'pixelWidth', '-g', 'pixelHeight', path)
        found = dict(re.findall(r'(pixelWidth|pixelHeight):\s*(\d+)', result.stdout))
        if len(found) == 2:
            return int(found['pixelWidth']), int(found['pixelHeight'])
    return None, None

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
def ocr_marks(img, scale=2):
    """OCR the screenshot into word-group marks: [{text,x,y,w,h,cx,cy,conf}].
    The image is upscaled `scale`x before recognition (thin gray form labels and
    small UI text fall below Tesseract's floor at native size) and coordinates
    are divided back down. Words on an OCR line are split into separate marks
    wherever the horizontal gap is wide (a menu bar "File Edit View" becomes
    three targets, not one), while tight runs stay merged into real labels."""
    src = img
    if scale and scale != 1:
        src = img.replace('.png', f'_x{scale}.png')
        if image_convert(img, '-resize', f'{scale*100}%', src).returncode != 0:
            src, scale = img, 1
        else:
            chmod_private(src)
    r = sh('tesseract', src, 'stdout', '--psm', '11', 'tsv')
    if r.returncode != 0:
        return []
    lines = {}                                         # line-key -> [words sorted by x]
    for row in r.stdout.splitlines()[1:]:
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
        if conf < 40 or not text:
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

def _seg_mark(seg):
    x0 = min(w['x0'] for w in seg); y0 = min(w['y0'] for w in seg)
    x1 = max(w['x1'] for w in seg); y1 = max(w['y1'] for w in seg)
    return {'text': ' '.join(w['t'] for w in seg), 'x': x0, 'y': y0,
            'w': x1-x0, 'h': y1-y0, 'cx': x0+(x1-x0)//2, 'cy': y0+(y1-y0)//2,
            'conf': round(sum(w['c'] for w in seg)/len(seg)), 'src': 'ocr'}

# Host / agent UI exclusion — default substrings for windows that photobomb scans
# (agent terminals, computerctrl itself). Override with COMPUTERCTRL_HOST_EXCLUDE
# (comma-separated) or COMPUTERCTRL_HOST_EXCLUDE=0 to disable.
_DEFAULT_HOST_EXCLUDE = (
    'grok', 'claude', 'computerctrl', 'computer-use', 'computerctrl hud',
    'lyca', 'codex', 'cursor', 'opencode', 'gemini', 'chatgpt',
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

def icon_marks(img, text_marks=None):
    """Vision-based region proposals for icon-only buttons — the OmniParser-style
    answer to controls OCR can't read (toolbar icons, dialog glyphs, a bare
    'OK'). Edges -> close into blobs -> connected components; keep icon-sized,
    roughly-square regions that DON'T overlap a text mark. The agent then taps
    the numbered icon by sight. Self-contained (ImageMagick), unlike the a11y bus."""
    text_marks = text_marks or []
    r = image_convert(img, '-colorspace', 'Gray', '-edge', '1', '-threshold', '30%',
                      '-morphology', 'Close', 'Octagon:2',
                      '-define', 'connected-components:verbose=true',
                      '-define', 'connected-components:area-threshold=40',
                      '-connected-components', '8', 'null:')
    out = []
    for line in r.stdout.splitlines():
        line = line.strip()
        m = re.match(r'^\d+:\s+(\d+)x(\d+)\+(\d+)\+(\d+)\s', line)
        if not m:
            continue
        w, h, x, y = (int(v) for v in m.groups())
        area = w * h
        if not (11 <= w <= 130 and 11 <= h <= 130):    # icon-sized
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
        if any(abs(m['cx']-k['cx']) < 12 and abs(m['cy']-k['cy']) < 12 for k in kept):
            continue
        kept.append(m)
    return kept[:80]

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

def smart_click(m, button='left', double=False):
    """Click a mark the most reliable way available.

    Robot: interactive a11y marks use doAction; otherwise exact center click.
    Human: soft-aim a center-biased point inside the mark's hitbox (any point in
    the interactive area is fine — good for UI demos and game hitboxes). Optional
    COMPUTERCTRL_HUMAN_USE_A11Y=1 restores a11y-first even in human mode.
    """
    use_a11y = True
    try:
        from input_style import is_human, human_prefer_a11y, soft_aim
        if is_human() and not human_prefer_a11y():
            use_a11y = False
    except Exception:
        soft_aim = None

    if (use_a11y and m.get('src') == 'a11y' and m.get('role') in ACTIONABLE_ROLES
            and button == 'left' and not double):
        # fast path: navigate the stored index path; fall back to a scoped walk
        act = None
        if m.get('native') == 'macos' and m.get('apath') is not None and m.get('pid'):
            try:
                from macos_native import action_by_path
                act = action_by_path(
                    m['pid'], m['apath'], m.get('role', ''), m.get('text', ''),
                )
            except Exception:
                act = None
        elif m.get('apath') is not None:
            act = atspi_action_by_path(m['apath'], m.get('role', ''), m.get('text', ''))
        if not act and m.get('native') != 'macos':
            act = atspi_do_action(m.get('role', ''), m.get('text', ''), m['cx'], m['cy'])
        if act:
            return f'a11y:{act}'

    if soft_aim is not None:
        ax, ay = soft_aim(mark=m)
    else:
        ax, ay = int(m['cx']), int(m['cy'])
    be.click(ax, ay, button, double)
    if ax != m.get('cx') or ay != m.get('cy'):
        return f'coord soft@({ax},{ay})'
    return 'coord'

def dedup(marks):
    """Drop marks whose centers coincide, preferring a11y > OCR > icon (real
    roles beat recognized text beat a bare region). Keeps the set legible when
    sources overlap on the same button."""
    rank = {'a11y': 0, 'ocr': 1, 'icon': 2}
    marks = sorted(marks, key=lambda m: rank.get(m['src'], 3))
    kept = []
    for m in marks:
        if any(abs(m['cx']-k['cx']) < 14 and abs(m['cy']-k['cy']) < 12 for k in kept):
            continue
        kept.append(m)
    return kept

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
        sh('xdotool', 'click', '--repeat', '2' if double else '1', b)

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

    def scan(self, out=None, window=None, cache=True, icons=False):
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
        shot = out.replace('.png', '_raw.png')
        ox = oy = 0
        if window is not None:
            wid = self._resolve(window)
            if not wid:
                return [], out
            ox, oy, _, _ = self._geom(wid)
            sh('import', '-window', wid, shot)                 # just this window
        else:
            self.screenshot(shot)
        chmod_private(shot)
        sig = image_signature(shot)
        if cache and sig and sig == _read_sig() and os.path.exists(MARKS_CACHE):
            marks = load_marks()
            if not os.path.exists(out):
                import shutil
                try:
                    shutil.copyfile(shot, out)
                    chmod_private(out)
                except OSError:
                    pass
            return marks, out                                  # unchanged -> reuse, no OCR
        # a11y is desktop-absolute; only meaningful for full-screen scans
        try:
            ocr = self._native().vision_ocr_marks(shot)
        except Exception as error:
            ocr = None
            if os.environ.get('COMPUTERCTRL_DEBUG') == '1':
                sys.stderr.write(f'macOS Vision OCR unavailable: {error}\n')
        if ocr is None:
            ocr = ocr_marks(shot)
        base = ocr
        host_rects = []
        if window is None:
            sw, sh_ = image_dimensions(shot)
            base = atspi_marks(sw, sh_, host_rects_out=host_rects) + base
        if icons:                                          # vision region proposals
            base = base + icon_marks(shot, ocr)
        # Drop agent/host UI so the mark set targets the user's apps, not us.
        # Pass screen size so near-fullscreen host rects are ignored.
        fsw, fsh = image_dimensions(shot)
        base = filter_host_marks(base, host_rects, screen_w=fsw, screen_h=fsh)
        marks = dedup(base)
        for i, m in enumerate(marks, 1):
            m['id'] = i
        annotate(shot, out, marks)
        chmod_private(out)
        for m in marks:                                        # local -> absolute
            if m['src'] != 'a11y':
                m['x'] += ox; m['y'] += oy; m['cx'] += ox; m['cy'] += oy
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
    if image_convert(*args[1:]).returncode == 0:
        chmod_private(dst)
    else:
        # Grounding JSON remains useful without ImageMagick. Return the raw PNG
        # so MCP callers still receive an image; status reports the missing
        # overlay dependency explicitly.
        import shutil
        try:
            shutil.copyfile(src, dst)
            chmod_private(dst)
        except OSError:
            pass

def grid_overlay(src, dst, major=100):
    """Overlay a labeled coordinate grid so a human/agent can read the exact
    pixel of ANY point — icons, canvas positions, unlabeled controls — straight
    off the image. This is the universal fallback for targets that have no OCR
    text and no a11y node: minor lines every major/2 px, labeled majors every
    `major` px. Works on any app, no detection required."""
    W, H = image_dimensions(src)
    if not W or not H:
        return False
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
    ok = image_convert(*args[1:]).returncode == 0
    if ok:
        chmod_private(dst)
    return ok

class MacOS:
    """macOS backend: signed app transport + direct development fallback."""
    name = 'macos'

    @staticmethod
    def _native():
        import macos_native
        return macos_native

    def screenshot(self, out):
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        ok = self._native().capture_screen(out)
        if ok:
            chmod_private(out)
        return ok

    def screenshot_region(self, out, region):
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        x, y, width, height = (int(value) for value in str(region).split(','))
        ok = self._native().capture_screen(out, region=(x, y, width, height))
        if ok:
            chmod_private(out)
        return ok

    def size(self):
        width, height = self._native().display_size()
        return f'{width} {height}'

    def move(self, x, y):
        x, y = int(x), int(y)
        last = getattr(self, '_last_pos', None)
        try:
            from input_style import animate_move, is_human
            if is_human() and last is not None:
                def _abs(px, py):
                    self._native().move(px, py)
                    self._last_pos = (px, py)
                animate_move(_abs, x, y, last_pos=last)
                return
        except Exception:
            pass
        self._native().move(x, y)
        self._last_pos = (x, y)

    def moverel(self, dx, dy):
        x, y = self._native().cursor_position()
        self.move(x + int(dx), y + int(dy))

    def click(self, x, y, button='left', double=False):
        x, y = int(x), int(y)
        hold = 0.02
        try:
            from input_style import click_hold_s, pre_click_s, sleep_s, is_human
            self.move(x, y)
            if is_human():
                sleep_s(pre_click_s())
                hold = click_hold_s()
        except Exception:
            self.move(x, y)
        self._native().click(x, y, button, bool(double), hold_s=hold)
        self._last_pos = (x, y)

    def drag(self, x1, y1, x2, y2, dnd=False):
        step_s = 0.012
        steps = 16
        try:
            from input_style import is_human, scale_delay
            if is_human():
                step_s = max(0.004, scale_delay(0.018))
                steps = 24
        except Exception:
            pass
        self._native().drag(
            int(x1), int(y1), int(x2), int(y2), steps=steps,
            step_s=step_s, dnd=bool(dnd),
        )
        self._last_pos = (int(x2), int(y2))

    def type(self, text):
        delay = 0.0
        try:
            from input_style import is_human, key_delay_s
            if is_human():
                # macos_native types character-at-a-time; use the baseline
                # delay here. Per-character punctuation variation remains in
                # clipboard-free Linux paths, while macOS keeps one native call.
                delay = key_delay_s(None)
        except Exception:
            pass
        self._native().type_text(text, delay_s=delay)

    def key(self, seq):
        self._native().key(seq)

    def scroll(self, amount):
        self._native().scroll(int(amount))

    def _resolve(self, ref):
        return self._native().resolve_window(ref)

    def _geom(self, window):
        return window['x'], window['y'], window['w'], window['h']

    def scan(self, out=None, window=None, cache=True, icons=False):
        if out is None:
            out = DEFAULT_SCAN
        ensure_dir(os.path.dirname(out) or state_dir())
        shot = out.replace('.png', '_raw.png')
        ox = oy = 0
        target = None
        if window is not None:
            target = self._resolve(window)
            if not target:
                return [], out
            ox, oy, width, height = self._geom(target)
            if not self._native().capture_screen(shot, window_id=target['id']):
                return [], out
        else:
            if not self.screenshot(shot):
                return [], out
        chmod_private(shot)
        sig = image_signature(shot)
        if cache and sig and sig == _read_sig() and os.path.exists(MARKS_CACHE):
            marks = load_marks()
            if not os.path.exists(out):
                import shutil
                try:
                    shutil.copyfile(shot, out)
                    chmod_private(out)
                except OSError:
                    pass
            return marks, out

        ocr = ocr_marks(shot)
        base = ocr
        host_rects = []
        screen_w, screen_h = image_dimensions(shot)
        if window is None:
            try:
                base = self._native().accessibility_marks(
                    screen_w, screen_h, host_rects_out=host_rects,
                ) + base
            except Exception as error:
                if os.environ.get('COMPUTERCTRL_DEBUG') == '1':
                    sys.stderr.write(f'macOS AX grounding unavailable: {error}\n')
        else:
            try:
                desktop_w, desktop_h = self._native().display_size()
                native_marks = self._native().accessibility_marks(
                    desktop_w, desktop_h, host_rects_out=host_rects,
                    pid=target['pid'],
                )
                # Window screenshots are local; translate global AX rectangles
                # for annotation, then the common post-pass restores them.
                window_marks = []
                for mark in native_marks:
                    if not (
                        ox <= mark['cx'] <= ox + target['w']
                        and oy <= mark['cy'] <= oy + target['h']
                    ):
                        continue
                    mark = dict(mark)
                    mark['x'] -= ox
                    mark['y'] -= oy
                    mark['cx'] -= ox
                    mark['cy'] -= oy
                    window_marks.append(mark)
                base = window_marks + base
                host_rects = []  # translated marks were already host-filtered
            except Exception as error:
                if os.environ.get('COMPUTERCTRL_DEBUG') == '1':
                    sys.stderr.write(f'macOS window AX grounding unavailable: {error}\n')
        if icons:
            base += icon_marks(shot, ocr)
        base = filter_host_marks(
            base, host_rects, screen_w=screen_w, screen_h=screen_h,
        )
        marks = dedup(base)
        for index, mark in enumerate(marks, 1):
            mark['id'] = index
        annotate(shot, out, marks)
        chmod_private(out)
        if target is not None:
            for mark in marks:
                mark['x'] += ox
                mark['y'] += oy
                mark['cx'] += ox
                mark['cy'] += oy
        secure_json_dump(marks, MARKS_CACHE)
        _write_sig(sig)
        return marks, out

    def windows(self):
        return self._native().windows()

    def activate(self, ref):
        return self._native().activate(ref)

    def movewin(self, ref, x, y):
        return self._native().move_window(ref, int(x), int(y))

    def sizewin(self, ref, w, h):
        return self._native().size_window(ref, int(w), int(h))

    def closewin(self, ref):
        return self._native().close_window(ref)

    def describe(self, x, y):
        return self._native().describe(int(x), int(y))

    def status(self):
        native = self._native()
        transport = native.transport_status()
        permissions = native.permission_status()
        permission_session = bool(
            permissions['accessibility']
            and permissions['postEvent']
            and permissions['listenEvent']
        )
        control = transport.get('control') if isinstance(transport.get('control'), dict) else {}
        app_owned = transport.get('mode') != 'app' or bool(control.get('ownedByCaller'))
        return {
            'backend': 'macos',
            'alive': True,
            'session': permission_session and app_owned and not bool(transport.get('paused')),
            'consentRequired': not all((
                permissions['screenCapture'], permissions['accessibility'],
                permissions['postEvent'], permissions['listenEvent'],
            )),
            'permissions': permissions,
            'transport': transport,
            'control': control,
        }

    def authorize(self):
        native = self._native()
        permissions = native.request_permissions()
        transport = native.transport_status()
        control = transport.get('control') if isinstance(transport.get('control'), dict) else {}
        permission_ready = all((
            permissions['screenCapture'], permissions['accessibility'],
            permissions['postEvent'], permissions['listenEvent'],
        ))
        app_owned = transport.get('mode') != 'app' or bool(control.get('ownedByCaller'))
        return {
            'backend': 'macos',
            'permissions': permissions,
            'ready': bool(permission_ready and app_owned and not transport.get('paused')),
            'restartRequired': not permission_ready,
            'transport': transport,
            'control': control,
            'settings': {
                'screenCapture': 'System Settings > Privacy & Security > Screen & System Audio Recording',
                'accessibility': 'System Settings > Privacy & Security > Accessibility',
                'inputMonitoring': 'System Settings > Privacy & Security > Input Monitoring',
            },
        }

    def end_session(self):
        return self._native().end_app_session()

class Wayland:
    name = 'wayland'
    # Real-desktop backend for GNOME/Fedora Wayland. Screenshot goes through the
    # XDG Screenshot portal (proven); input goes through the RemoteDesktop portal
    # (per-session consent + a PipeWire stream for absolute pointer motion),
    # driven by wayland_input.py which keeps one consented session alive.
    HELPER = os.path.join(os.path.dirname(__file__), 'wayland_input.py')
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
            oneshot = verb not in self._NO_ONESHOT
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
            s.sendall((tok + '\n' + json.dumps([str(x) for x in a])).encode())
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
                    chmod_private(out)
                    return True
                # Unavailable buffer → no point spinning
                if isinstance(fr, dict) and fr.get('error') == 'frame_buffer_unavailable':
                    break
                _t.sleep(0.05)
        r = sh('python3', os.path.join(os.path.dirname(__file__), 'portal_shot.py'), '60')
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

    def grab_frame(self, out):
        """Force stream frame only (no portal fallback)."""
        parent = os.path.dirname(out)
        if parent:
            ensure_dir(parent)
        fr = self._in('frame', out)
        if isinstance(fr, dict) and fr.get('ok'):
            chmod_private(out)
        return fr if isinstance(fr, dict) else {'ok': False, 'error': str(fr)}

    def size(self): return sh('python3', self.HELPER, 'size').stdout.strip() or 'portal'
    # OCR/grid grounding is display-agnostic — reuse the X11 image pipeline on a
    # portal screenshot. Only raw input differs between backends.
    scan = X11.scan
    _geom = X11._geom
    def _resolve(self, ref): return None                 # no xdotool; use coords/marks

    # Cache stream geometry so a11y/desktop-absolute coords map into the
    # ScreenCast stream (absolute pointer is stream-relative, not virtual desktop).
    _stream_geom = None       # {'size': [w,h]|None, 'position': [x,y]|None, 'at': monotonic}
    _STREAM_GEOM_TTL = 30.0   # refresh occasionally; authorize sets once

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
        """Map desktop-absolute (a11y/OCR) coords into stream space when possible.

        Portal NotifyPointerMotionAbsolute is relative to the shared stream,
        not the virtual desktop. Rules:
          1. If already inside [0,w)×[0,h), treat as stream-relative (agent
             screenshot coords / soft-aim on stream frames).
          2. Else if streamPosition is (ox,oy) and the point lies on that
             monitor, subtract the origin (a11y desktop coords).
          3. Clamp into the stream rect so the portal never sees out-of-range.
        Safe no-op when geometry is unknown.
        """
        try:
            xf, yf = float(x), float(y)
        except (TypeError, ValueError):
            return x, y
        g = self._refresh_stream_geom()
        if not g:
            return int(round(xf)), int(round(yf))
        size = g.get('size')
        pos = g.get('position')
        sw = sh = None
        if size and len(size) >= 2:
            try:
                sw, sh = float(size[0]), float(size[1])
            except (TypeError, ValueError):
                sw = sh = None
        if sw and sh and sw > 0 and sh > 0:
            in_stream = 0 <= xf < sw and 0 <= yf < sh
            if not in_stream and pos and len(pos) >= 2:
                try:
                    ox, oy = float(pos[0]), float(pos[1])
                except (TypeError, ValueError):
                    ox = oy = 0.0
                if ox != 0 or oy != 0:
                    on_monitor = (
                        ox - 2 <= xf <= ox + sw + 2
                        and oy - 2 <= yf <= oy + sh + 2
                    )
                    if on_monitor:
                        xf, yf = xf - ox, yf - oy
            xf = max(0.0, min(sw - 1.0, xf))
            yf = max(0.0, min(sh - 1.0, yf))
        return int(round(xf)), int(round(yf))

    def move(self, x, y):
        mx, my = self.map_pointer(x, y)
        self._in('move', mx, my)
    def moverel(self, dx, dy): self._in('moverel', dx, dy)
    def click(self, x, y, button='left', double=False):
        mx, my = self.map_pointer(x, y)
        self._in('click', mx, my, button, '2' if double else '1')
    def drag(self, x1, y1, x2, y2, dnd=False):
        a, b = self.map_pointer(x1, y1)
        c, d = self.map_pointer(x2, y2)
        self._in('drag', a, b, c, d, '1' if dnd else '0')
    def type(self, text): self._in('type', text)
    def key(self, seq): self._in('key', seq)
    def scroll(self, amount): self._in('scroll', amount)
    def strokes(self, *a, **k):
        raise RuntimeError(
            'strokes is only supported on the x11 backend (paint-app batch helper). '
            'On Wayland use scan/tap/drag for interactive drawing, or run with '
            'COMPUTERCTRL_BACKEND=x11 against an X display.'
        )
    def windows(self):
        sys.stderr.write('wayland: no window list (Wayland hides global window geometry); target by scan marks/coords.\n')
        return []

if BACKEND == 'x11':
    be = X11()
elif BACKEND == 'wayland':
    be = Wayland()
elif BACKEND in ('macos', 'darwin', 'mac'):
    be = MacOS()
else:
    raise RuntimeError(
        f'unsupported ComputerCTRL backend {BACKEND!r}; expected x11, wayland, or macos'
    )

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
        return json.load(open(MARKS_CACHE))
    except Exception:
        return []

def find(text):
    q = text.lower()
    return [m for m in load_marks() if q in m['text'].lower()]

def locate(query):
    """Resolve a text query to a click point, with SUB-WORD interpolation.
    Tight menu bars OCR as one mark ("File Edit View ... Tools Help"); when the
    query is a substring, estimate its x by the character offset of the match
    across the mark's width (menu text is ~evenly spaced). Prefers a mark whose
    whole text closely equals the query (a real standalone target) over a
    substring hit. Returns {cx,cy,text,via,mark} or None.
    `mark` is the source mark when the hit is a whole-mark match (exact/match),
    so callers can prefer a11y actions via smart_click; None for sub-word hits."""
    q = query.lower()
    marks = load_marks()
    exact = [m for m in marks if m['text'].lower() == q]
    if exact:
        m = exact[0]
        return {'cx': m['cx'], 'cy': m['cy'], 'text': m['text'], 'via': 'exact', 'mark': m}
    subs = [m for m in marks if q in m['text'].lower()]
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
    import time as _t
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

def tap_verified(target, expect=None, button='left', double=False, retries=1, settle=1.0):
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

def fill(label, text, dx=0, dy=18):
    """Anchor-relative form fill: empty inputs have no OCR text, so target them
    by the offset from their visible label. Clicks (label.cx+dx, label.bottom+dy)
    — just inside the input beneath/around the label — then types. Resilient to
    window moves because it re-grounds off the label, not absolute pixels.
    Never echoes the typed value unless COMPUTERCTRL_ECHO_VALUES=1."""
    ms = find(label)
    if not ms:
        print(f'no label matching "{label}" (run scan first)'); sys.exit(1)
    m = ms[0]
    # Soft field: a short band under the label (human: aim inside the band).
    field = {
        'x': m['x'] + min(dx, 0),
        'y': m['y'] + m['h'] + max(0, dy - 4),
        'w': max(m.get('w', 40), 40),
        'h': max(18, abs(dy) + 8),
        'cx': m['cx'] + dx,
        'cy': m['y'] + m['h'] + dy,
    }
    try:
        from input_style import soft_aim
        tx, ty = soft_aim(mark=field)
    except Exception:
        tx, ty = m['cx'] + dx, m['y'] + m['h'] + dy
    be.click(tx, ty)
    import time as _t; _t.sleep(0.3)
    be.type(text)
    shown = f'"{text}"' if echo_values() else redact_value(text)
    print(f'filled "{label}" (@ {tx},{ty}) <- {shown}')

def paste(text):
    """Type arbitrary text via the clipboard (pbcopy/wl-copy/xclip) instead of
    synthesizing per-character keystrokes. Handles unicode, punctuation, emoji,
    long strings, and non-US layouts — everything the keycode map can't. The
    robust default for entering text. Leaves content on the system clipboard
    (inherent to the technique). Never echoes the value unless
    COMPUTERCTRL_ECHO_VALUES=1."""
    import shutil, time as _t
    if getattr(be, 'name', '') == 'macos' and shutil.which('pbcopy'):
        subprocess.run(['pbcopy'], input=text.encode(), check=True)
    elif shutil.which('wl-copy'):
        # wl-copy stays in the foreground to SERVE the selection (Wayland needs a
        # live owner), so run it detached and keep it alive — don't wait on it.
        pr = subprocess.Popen(['wl-copy'], stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pr.stdin.write(text.encode()); pr.stdin.close()
    elif shutil.which('xclip'):
        subprocess.Popen(['xclip', '-selection', 'clipboard'], stdin=subprocess.PIPE).communicate(text.encode())
    else:
        be.type(text)
        if echo_values():
            return f'typed (no clipboard tool; fell back to keystrokes): {text!r}'
        return f'typed {len(text)} chars (no clipboard tool; fell back to keystrokes)'
    _t.sleep(0.3)
    be.key('cmd+v' if getattr(be, 'name', '') == 'macos' else 'ctrl+v')
    if echo_values():
        return f'pasted {len(text)} chars: {text!r}'
    return f'pasted {len(text)} chars'

def switchwin(title):
    """Focus a window by title. X11 raises it directly; Wayland has no external
    raise, so it drives the GNOME Activities overview: Super -> scan the window
    thumbnails -> tap the one whose title matches (the reliable pattern for
    multi-window flows on Wayland)."""
    import time as _t
    if getattr(be, 'name', '') in ('x11', 'macos'):
        return {'via': f'{be.name}-activate', 'id': be.activate(title)}
    be.key('super'); _t.sleep(1.3)
    be.scan(DEFAULT_OVERVIEW, cache=False)
    t = locate(title)
    if t:
        be.click(t['cx'], t['cy']); _t.sleep(1.0)
        return {'via': 'overview', 'tapped': t['text'], 'at': [t['cx'], t['cy']]}
    be.key('Escape')
    return {'via': 'overview', 'error': f'no window titled "{title}" in overview'}

def cursorpos():
    """Where is the pointer? Wayland can't be queried, so the daemon tracks the
    last commanded position; X11 asks xdotool."""
    if getattr(be, 'name', '') == 'wayland':
        r = be._in('cursorpos')
        return r if isinstance(r, dict) else {'error': 'no daemon'}
    if getattr(be, 'name', '') == 'macos':
        x, y = be._native().cursor_position()
        return {'x': x, 'y': y}
    out = sh('xdotool', 'getmouselocation', '--shell').stdout
    d = dict(l.split('=', 1) for l in out.strip().splitlines() if '=' in l)
    return {'x': int(d.get('X', 0)), 'y': int(d.get('Y', 0))}

def _load_action_plan(path):
    """Read a private, bounded standard computer-action plan."""
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('action plan must be a regular file owned by the current user')
    if info.st_mode & 0o077:
        raise ValueError('action plan must be private (mode 0600)')
    if info.st_size > 1024 * 1024:
        raise ValueError('action plan exceeds 1 MiB')
    with open(path, encoding='utf-8') as stream:
        plan = json.load(stream)
    if not isinstance(plan, dict) or plan.get('version') != 1:
        raise ValueError('action plan version must be 1')
    actions = plan.get('actions')
    if not isinstance(actions, list) or not 1 <= len(actions) <= 20:
        raise ValueError('action plan must contain 1 to 20 actions')
    return actions

def _action_coord(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100000:
        raise ValueError(f'{name} must be an integer coordinate')
    return value

def _action_keys(value, name='keys', maximum=20):
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f'{name} must be a bounded array')
    if any(not isinstance(item, str) or not item or len(item) > 100 for item in value):
        raise ValueError(f'{name} contains an invalid key')
    return value

def _normalize_computer_key(value):
    aliases = {
        'ESC': 'escape', 'ESCAPE': 'escape', 'ENTER': 'return', 'RETURN': 'return',
        'SPACE': 'space', 'SPACEBAR': 'space', 'BACKSPACE': 'backspace',
        'DELETE': 'delete', 'TAB': 'tab', 'ARROWUP': 'up', 'ARROWDOWN': 'down',
        'ARROWLEFT': 'left', 'ARROWRIGHT': 'right', 'PAGEUP': 'pageup',
        'PAGEDOWN': 'pagedown', 'HOME': 'home', 'END': 'end',
    }
    parts = [part.strip() for part in str(value).replace('-', '+').split('+') if part.strip()]
    mapped = []
    for part in parts:
        upper = part.upper()
        if upper in ('CTRL', 'CONTROL'): mapped.append('ctrl')
        elif upper in ('ALT', 'OPTION'): mapped.append('alt')
        elif upper in ('CMD', 'COMMAND', 'META', 'SUPER'): mapped.append('cmd' if sys.platform == 'darwin' else 'super')
        elif upper == 'SHIFT': mapped.append('shift')
        else: mapped.append(aliases.get(upper, part.lower()))
    return '+'.join(mapped)

def execute_computer_actions(actions):
    """Execute a validated Responses-style action batch, failing at first error."""
    if getattr(be, 'name', '') == 'macos':
        native = be._native()
        result = native.app_computer_actions(actions)
        if result is not None:
            return {'success': True, 'optimized': True, **result}

    completed = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict) or not isinstance(action.get('type'), str):
            raise ValueError(f'action {index} must be an object with a type')
        kind = action['type']
        allowed = {
            'click': {'type', 'x', 'y', 'button', 'keys'},
            'double_click': {'type', 'x', 'y', 'button', 'keys'},
            'move': {'type', 'x', 'y'},
            'drag': {'type', 'path', 'keys'},
            'scroll': {'type', 'x', 'y', 'scroll_x', 'scroll_y', 'keys'},
            'keypress': {'type', 'keys'},
            'type': {'type', 'text'},
            'paste': {'type', 'text'},
            'wait': {'type', 'seconds'},
            'screenshot': {'type', 'seconds'},
        }
        if kind not in allowed:
            raise ValueError(f'unsupported action type: {kind}')
        extra = set(action) - allowed[kind]
        if extra:
            raise ValueError(f'action {index} has unknown field: {sorted(extra)[0]}')
        if kind not in ('wait', 'screenshot'):
            killed = require_not_killed()
            if killed is not None:
                raise RuntimeError('automation is paused by the emergency stop')
        if kind in ('click', 'double_click'):
            if _action_keys(action.get('keys', []), maximum=8):
                raise ValueError('mouse modifiers require the ComputerCTRL.app native batch host')
            x, y = _action_coord(action.get('x'), 'x'), _action_coord(action.get('y'), 'y')
            button = action.get('button', 'left')
            if button not in ('left', 'right', 'middle'):
                raise ValueError('button must be left, right, or middle')
            be.click(x, y, button, kind == 'double_click')
        elif kind == 'move':
            be.move(_action_coord(action.get('x'), 'x'), _action_coord(action.get('y'), 'y'))
        elif kind == 'drag':
            if _action_keys(action.get('keys', []), maximum=8):
                raise ValueError('drag modifiers require the ComputerCTRL.app native batch host')
            path = action.get('path')
            if not isinstance(path, list) or not 2 <= len(path) <= 500:
                raise ValueError('drag path must contain 2 to 500 points')
            points = [
                (_action_coord(point.get('x'), 'path.x'), _action_coord(point.get('y'), 'path.y'))
                if isinstance(point, dict) else (_ for _ in ()).throw(ValueError('drag path points must be objects'))
                for point in path
            ]
            be.drag(points[0][0], points[0][1], points[-1][0], points[-1][1])
        elif kind == 'scroll':
            if _action_keys(action.get('keys', []), maximum=8):
                raise ValueError('scroll modifiers require the ComputerCTRL.app native batch host')
            be.move(_action_coord(action.get('x'), 'x'), _action_coord(action.get('y'), 'y'))
            sx, sy = action.get('scroll_x', 0), action.get('scroll_y')
            if isinstance(sx, bool) or not isinstance(sx, int) or abs(sx) > 100000:
                raise ValueError('scroll_x must be a bounded integer')
            if isinstance(sy, bool) or not isinstance(sy, int) or abs(sy) > 100000:
                raise ValueError('scroll_y must be a bounded integer')
            dominant = sy if abs(sy) >= abs(sx) else sx
            if dominant:
                lines = max(1, min(100, (abs(dominant) + 99) // 100))
                be.scroll(-lines if dominant > 0 else lines)
        elif kind == 'keypress':
            keys = _action_keys(action.get('keys'))
            if not keys:
                raise ValueError('keypress keys cannot be empty')
            for sequence in keys:
                be.key(_normalize_computer_key(sequence))
        elif kind in ('type', 'paste'):
            text = action.get('text')
            if not isinstance(text, str) or len(text) > 20000:
                raise ValueError('typed text must be at most 20,000 characters')
            if kind == 'type': be.type(text)
            else: paste(text)
        elif kind == 'wait':
            seconds = action.get('seconds', 2)
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= 5:
                raise ValueError('wait seconds must be between 0 and 5')
            import time as _time
            _time.sleep(seconds)
        completed.append({'index': index, 'type': kind})
    return {'success': True, 'optimized': False, 'count': len(completed), 'actions': completed}

p = argparse.ArgumentParser(
    description='OS computer-use harness (screenshot, ground, act).',
    epilog=(
        'State defaults to $XDG_STATE_HOME/computerctrl/ on Linux or '
        '~/Library/Application Support/computerctrl/ on macOS (override with '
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
pt = sub.add_parser(
    'paste',
    help='Paste text via the native clipboard shortcut',
    description=(
        'Paste text via the system clipboard (pbcopy/wl-copy/xclip) then the native paste chord. '
        'WARNING: the technique leaves the content on the system clipboard until '
        'something else overwrites it. Typed value is never echoed unless '
        'COMPUTERCTRL_ECHO_VALUES=1.'
    ),
)
pt.add_argument('text')
add('switchwin', 'title'); sub.add_parser('cursorpos'); sub.add_parser('status')
sub.add_parser('authorize', help='Explicitly request OS desktop capture/input permission')
sub.add_parser('end_session', help='Release this macOS app control lease')
actions_parser = add('actions', 'plan')
actions_parser.description = 'Execute a private versioned batch of standard computer actions.'
add('move','x','y'); add('moverel','dx','dy')
c = add('click','x','y'); c.add_argument('--button', default='left'); c.add_argument('--double', action='store_true')
dg = add('drag','x1','y1','x2','y2'); dg.add_argument('--dnd', action='store_true')
ty = sub.add_parser('type', help='Type text into the focused control (value not echoed unless COMPUTERCTRL_ECHO_VALUES=1)')
ty.add_argument('text')
add('key','seq'); add('scroll','amount'); sub.add_parser('size')
sub.add_parser('windows'); add('activate','ref'); add('movewin','ref','x','y'); add('sizewin','ref','w','h'); add('closewin','ref'); add('describe','x','y')
sc = add('scan'); sc.add_argument('out', nargs='?', default=DEFAULT_SCAN); sc.add_argument('--diff', action='store_true'); sc.add_argument('--grid', action='store_true'); sc.add_argument('--icons', action='store_true'); sc.add_argument('--window', default=None); sc.add_argument('--no-cache', dest='cache', action='store_false')
gr = add('grid', 'out'); gr.add_argument('--major', type=int, default=100)
add('find','text')
tp = add('tap','n'); tp.add_argument('--button', default='left'); tp.add_argument('--double', action='store_true'); tp.add_argument('--expect', default=None)
fl = sub.add_parser('fill', help='Fill a field by label (typed value not echoed unless COMPUTERCTRL_ECHO_VALUES=1)')
fl.add_argument('label'); fl.add_argument('text'); fl.add_argument('--dx', type=int, default=0); fl.add_argument('--dy', type=int, default=18)
st = add('strokes','plan','ox','oy'); st.add_argument('--colors', default=None)
wf = add('wait_for','text'); wf.add_argument('--timeout', type=float, default=15); wf.add_argument('--window', default=None)
tt = add('track_tap', 'text'); tt.add_argument('--timeout', type=float, default=15); tt.add_argument('--window', default=None); tt.add_argument('--button', default='left'); tt.add_argument('--double', action='store_true')
pl = add('play','path'); pl.add_argument('--no-loop', dest='loop', action='store_false'); pl.add_argument('--geometry', default='640x360'); pl.add_argument('--pos', default='380,120')
tl = add('timeline','trace'); tl.add_argument('--har', default=None); tl.add_argument('--actions', default=None)
# When imported as a library (tests), skip the CLI: cmd=None => no branch fires.
args = p.parse_args() if __name__ == '__main__' else argparse.Namespace(cmd=None)

# Stamp every issued command into the trace (issue-time is the alignment anchor;
# robust to branches that sys.exit before returning).
if getattr(args, 'cmd', None) and args.cmd != 'timeline':
    _ev = {'cmd': args.cmd}
    for _k in ('x', 'y', 'text', 'ref', 'n', 'label', 'path', 'url', 'out', 'seq'):
        if hasattr(args, _k):
            _ev[_k if _k != 'out' else 'artifact'] = getattr(args, _k)
    trace_event(_ev)

if args.cmd == 'screenshot':
    region = getattr(args, 'region', None)
    if region and getattr(be, 'name', '') == 'macos':
        try:
            ok = be.screenshot_region(args.out, region)
        except Exception as e:
            sys.stderr.write(f'region capture failed: {e}\n')
            ok = False
    else:
        ok = be.screenshot(args.out)
    if ok and region and getattr(be, 'name', '') != 'macos':  # crop to x,y,w,h
        try:
            x, y, w, h = (int(v) for v in region.split(','))
            ok = image_convert(
                args.out, '-crop', f'{w}x{h}+{x}+{y}', '+repage', args.out,
            ).returncode == 0
        except Exception as e:
            sys.stderr.write(f'region crop failed: {e}\n')
            ok = False
    if ok and getattr(args, 'grid', False):
        ok = grid_overlay(args.out, args.out)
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
            sys.exit(2)
        r = be.grab_frame(args.out)
        print(json.dumps(r))
        sys.exit(0 if r.get('ok') else 2)
elif args.cmd == 'paste': print(paste(args.text))
elif args.cmd == 'switchwin': print(json.dumps(switchwin(args.title)))
elif args.cmd == 'cursorpos': print(json.dumps(cursorpos()))
elif args.cmd == 'status':
    if getattr(be, 'name', '') == 'wayland':
        # oneshot disabled for status — never hangs on portal Start
        st = be._in('status')
        if not isinstance(st, dict):
            st = {'raw': str(st)}
        st.setdefault('backend', 'wayland')
        st.setdefault('socket', getattr(be, 'SOCK', DEFAULT_WL_SOCK))
    elif getattr(be, 'name', '') == 'macos':
        st = be.status()
    else:
        st = {'backend': 'x11', 'alive': True, 'session': True, 'consentRequired': False}
    if getattr(be, 'name', '') == 'macos' and isinstance(st.get('control'), dict):
        st['sessionLock'] = st['control']
        st['sessionId'] = os.environ.get('COMPUTERCTRL_SESSION_ID') or f'cli-{os.getppid()}'
    else:
        try:
            import session_lock
            sid = os.environ.get('COMPUTERCTRL_SESSION_ID') or f'cli-{os.getpid()}'
            st['sessionLock'] = session_lock.check(sid)
            st['sessionId'] = sid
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
    print(json.dumps(st))
elif args.cmd == 'authorize':
    if getattr(be, 'name', '') == 'macos':
        result = be.authorize()
        print(json.dumps(result))
    elif getattr(be, 'name', '') == 'wayland':
        print(json.dumps({
            'backend': 'wayland',
            'ready': False,
            'message': 'Start wayland_input.py daemon or call MCP computer_authorize_input.',
        }))
        sys.exit(2)
    else:
        print(json.dumps({'backend': getattr(be, 'name', '?'), 'ready': True, 'consentRequired': False}))
elif args.cmd == 'end_session':
    if getattr(be, 'name', '') == 'macos':
        print(json.dumps(be.end_session()))
    else:
        print(json.dumps({'released': False, 'backend': getattr(be, 'name', '?')}))
elif args.cmd == 'actions':
    try:
        print(json.dumps(execute_computer_actions(_load_action_plan(args.plan))))
    except Exception as error:
        print(json.dumps({'success': False, 'code': 'ACTION_BATCH_FAILED', 'error': str(error)}))
        sys.exit(2)
elif args.cmd == 'grid':
    be.screenshot(args.out)
    print('OK' if grid_overlay(args.out, args.out, args.major) else 'FAIL')
elif args.cmd == 'size': print(be.size())
elif args.cmd == 'move':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    be.move(args.x, args.y)
elif args.cmd == 'moverel':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    be.moverel(args.dx, args.dy)
elif args.cmd == 'click':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    gate = require_fresh_frame()
    if gate is not None:
        print(json.dumps(gate)); sys.exit(3)
    try:
        from input_style import soft_aim, is_human
        if is_human():
            ax, ay = soft_aim(cx=args.x, cy=args.y)
        else:
            ax, ay = int(args.x), int(args.y)
    except Exception:
        ax, ay = int(args.x), int(args.y)
    be.click(ax, ay, args.button, args.double)
    print('clicked' if (ax, ay) == (int(args.x), int(args.y)) else f'clicked soft@({ax},{ay})')
elif args.cmd == 'drag': be.drag(args.x1, args.y1, args.x2, args.y2, getattr(args,'dnd',False)); print('dragged')
elif args.cmd == 'type':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    be.type(args.text)
    if echo_values():
        print(f'typed {len(args.text)} chars: {args.text!r}')
    else:
        print(f'typed {len(args.text)} chars')
elif args.cmd == 'key':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    be.key(args.seq); print('key')
elif args.cmd == 'scroll':
    kg = require_not_killed()
    if kg is not None:
        print(json.dumps(kg)); sys.exit(4)
    be.scroll(args.amount); print('scrolled')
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
        sys.exit(3)
    marks, out = be.scan(args.out, window=args.window, cache=args.cache, icons=args.icons)
    if getattr(args, 'grid', False): grid_overlay(out, out)
    print(f'{len(marks)} marks -> {out}')
    if args.diff:
        d = scan_diff(marks)
        print('DIFF ' + json.dumps(d))
    print(json.dumps([{'id':m['id'],'text':m['text'],'cx':m['cx'],'cy':m['cy'],'src':m['src']} for m in marks], indent=1))
elif args.cmd == 'find':
    print(json.dumps(find(args.text), indent=1))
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
            be.click(ax, ay, args.button, args.double)
            print(f'tapped "{t["text"]}" @ {ax},{ay} via {t["via"]}')
elif args.cmd == 'fill':
    fill(args.label, args.text, args.dx, args.dy)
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
        sys.exit(2)
    try:
        cs = args.colors.split(',') if args.colors else None
        n = be.strokes(args.plan, args.ox, args.oy, cs)
        print(f'executed {n} strokes')
    except (AttributeError, RuntimeError) as e:
        print(json.dumps({'ok': False, 'error': 'strokes_failed', 'message': str(e)}))
        sys.exit(2)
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
    sys.exit(0 if r.get('ok') else 2)
elif args.cmd == 'play':
    print('playing' if play(args.path, loop=args.loop, geometry=args.geometry, pos=args.pos) else 'FAIL')
elif args.cmd == 'timeline':
    print(json.dumps(timeline(args.trace, args.har, args.actions), indent=1))
