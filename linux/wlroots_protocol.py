"""Offline helpers for wlroots selection, layout coordinates and our XKB map.

No host keymap is consulted. Each symbol gets a one-level key, so literal text
does not depend on the user's layout, Caps Lock or a physical Shift key.
"""
import math

REQUIRED_GLOBALS = {'zwlr_virtual_pointer_manager_v1', 'zwp_virtual_keyboard_manager_v1'}
MODIFIERS = {0xffe1: ('Shift', 1), 0xffe3: ('Control', 4),
             0xffe9: ('Mod1', 8), 0xffeb: ('Mod4', 64)}
NAMED = {'enter': 0xff0d, 'return': 0xff0d, 'tab': 0xff09,
         'escape': 0xff1b, 'backspace': 0xff08, 'delete': 0xffff,
         'up': 0xff52, 'down': 0xff54, 'left': 0xff51, 'right': 0xff53,
         'home': 0xff50, 'end': 0xff57, 'pageup': 0xff55, 'pagedown': 0xff56,
         'insert': 0xff63, 'space': 32, 'ctrl': 0xffe3, 'control': 0xffe3,
         'shift': 0xffe1, 'alt': 0xffe9, 'super': 0xffeb, 'meta': 0xffeb}
NAMED.update({f'f{i}': 0xffbe + i - 1 for i in range(1, 13)})


def unicode_keysym(char):
    if char in ('\n', '\r'): return NAMED['enter']
    if char == '\t': return NAMED['tab']
    code = ord(char)
    if code == 0 or 0xd800 <= code <= 0xdfff:
        raise ValueError('Text must contain valid non-NUL Unicode characters')
    return code if code < 256 else 0x1000000 + code


def chord_symbols(sequence):
    symbols = []
    for part in sequence.split('+'):
        symbol = unicode_keysym(part) if len(part) == 1 else NAMED.get(part.lower())
        if symbol is None:
            raise ValueError(f'unknown key in chord: {sequence}')
        symbols.append(symbol)
    return symbols


def generate_keymap(symbols):
    """Return (NUL-terminated XKB text, keysym -> evdev keycode).

    XKB keycodes are evdev + 8. Upload a fresh map only with all keys released.
    Keep maps within 248 keys, including the four fixed modifier symbols.
    """
    unique = list(dict.fromkeys([*MODIFIERS, *symbols]))
    if len(unique) > 248:
        raise ValueError('Too many symbols for one keymap; split text into chunks')
    codes = {symbol: index + 8 for index, symbol in enumerate(unique)}
    names = {symbol: f'K{code:03d}' for symbol, code in codes.items()}
    keycodes = '\n'.join(f'<{names[s]}> = {code};' for s, code in codes.items())
    keys = '\n'.join(f'key <{names[s]}> {{ type="ONE_LEVEL", symbols[Group1]=[ 0x{s:x} ] }};'
                     for s in unique)
    modifiers = '\n'.join(f'modifier_map {name} {{ <{names[s]}> }};'
                          for s, (name, _) in MODIFIERS.items())
    text = ('xkb_keymap {\n'
            f'xkb_keycodes "computerctrl" {{ minimum=8; maximum=255; {keycodes} }};\n'
            'xkb_types "computerctrl" { type "ONE_LEVEL" { modifiers=None; level_name[Level1]="Any"; }; };\n'
            'xkb_compatibility "computerctrl" {};\n'
            f'xkb_symbols "computerctrl" {{ {keys}\n{modifiers} }};\n'
            '};\n\0')
    return text, {symbol: code - 8 for symbol, code in codes.items()}


def unsupported_portal_error(error):
    # Do not treat a cancelled/denied request, timeout, bus disconnect or a
    # generic portal Response(2) as permission to bypass portal consent.
    message = str(error).lower().replace('_', '').replace(' ', '').replace('-', '')
    return any(term in message for term in ('unknowninterface', 'unknownmethod',
               'notsupported', 'notsupport', 'serviceunknown', 'namehasnoowner'))


def select_backend(override, portal_available, globals_available):
    if override not in ('auto', 'portal', 'wlroots'):
        raise ValueError('COMPUTERCTRL_WAYLAND_INPUT must be portal, wlroots or auto')
    if override == 'portal' or (override == 'auto' and portal_available):
        return 'portal'
    missing = REQUIRED_GLOBALS - set(globals_available)
    if missing:
        raise RuntimeError('wlroots input unavailable; missing registry globals: ' + ', '.join(sorted(missing)))
    return 'wlroots'


def output_rectangle(output):
    if output.get('logical_size'):
        return (*output['logical_position'], *output['logical_size'])
    width, height = output['mode']
    if output.get('transform', 0) in (1, 3, 5, 7):
        width, height = height, width
    scale = max(1, output.get('scale', 1))
    return (*output.get('position', (0, 0)), width // scale, height // scale)


def layout_extent(outputs):
    rectangles = [output_rectangle(output) for output in outputs]
    if not rectangles or any(w <= 0 or h <= 0 for _, _, w, h in rectangles):
        raise RuntimeError('Compositor did not report usable output geometry')
    left = min(r[0] for r in rectangles)
    top = min(r[1] for r in rectangles)
    return (left, top, max(x+w for x, y, w, h in rectangles)-left,
            max(y+h for x, y, w, h in rectangles)-top)


def absolute_motion(x, y, pixels, viewport, extent):
    """Screenshot pixels -> normalized full-layout protocol coordinates.

    viewport is a logical (x,y,w,h) desktop rectangle; extent includes outputs
    at negative origins. 1024 subdivisions retain fractional logical motion.
    """
    x, y = float(x), float(y)
    if not all(math.isfinite(v) for v in (x, y)):
        raise ValueError('Pointer coordinates must be finite')
    if not (0 <= x < pixels[0] and 0 <= y < pixels[1]):
        raise ValueError('Pointer must be inside the selected screenshot')
    vx, vy, vw, vh = viewport
    ex, ey, ew, eh = extent
    if ew * 1024 > 0xffffffff or eh * 1024 > 0xffffffff:
        raise ValueError('Output layout exceeds protocol coordinate range')
    return (int((vx-ex+x*vw/pixels[0])*1024),
            int((vy-ey+y*vh/pixels[1])*1024), ew*1024, eh*1024)
