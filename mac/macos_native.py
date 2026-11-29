#!/usr/bin/env python3
"""Native macOS primitives for ComputerCTRL.

The module deliberately uses only Python's standard library plus macOS system
frameworks.  Screenshots are handled by ``screencapture`` in computerctrl.py;
this file owns Quartz input, permission preflights, window metadata, and the
AXUIElement accessibility tree.

macOS protects these operations with independent Privacy & Security grants:

* Screen & System Audio Recording -- screenshots and window names
* Accessibility -- posted input and AXUIElement inspection/control
* Input Monitoring -- the global emergency-stop event tap on systems that list
  it separately

Permission *status* functions below are passive. ``request_permissions`` is the
only function that may display an OS prompt, and is called only by the explicit
``computerctrl authorize`` / MCP authorization command.
"""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_int,
    c_int32,
    c_int64,
    c_long,
    c_size_t,
    c_uint16,
    c_uint32,
    c_uint64,
    c_ubyte,
    c_void_p,
)
from typing import Any, Optional


if sys.platform != 'darwin':
    raise ImportError('macos_native is only available on macOS')


_CORE_GRAPHICS = '/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics'
_APPLICATION_SERVICES = (
    '/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices'
)
_CORE_FOUNDATION = '/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation'

cg = ctypes.CDLL(_CORE_GRAPHICS)
ax = ctypes.CDLL(_APPLICATION_SERVICES)
cf = ctypes.CDLL(_CORE_FOUNDATION)

CFRef = c_void_p
CFIndex = c_long
CF_ENCODING_UTF8 = 0x08000100
CF_NUMBER_SINT64 = 4
AX_VALUE_CGPOINT = 1
AX_VALUE_CGSIZE = 2


class CGPoint(Structure):
    _fields_ = [('x', c_double), ('y', c_double)]


class CGSize(Structure):
    _fields_ = [('width', c_double), ('height', c_double)]


class CGRect(Structure):
    _fields_ = [('origin', CGPoint), ('size', CGSize)]


def _configure_symbols() -> None:
    # Core Foundation
    cf.CFRelease.argtypes = [CFRef]
    cf.CFStringCreateWithCString.argtypes = [CFRef, c_char_p, c_uint32]
    cf.CFStringCreateWithCString.restype = CFRef
    cf.CFStringGetLength.argtypes = [CFRef]
    cf.CFStringGetLength.restype = CFIndex
    cf.CFStringGetMaximumSizeForEncoding.argtypes = [CFIndex, c_uint32]
    cf.CFStringGetMaximumSizeForEncoding.restype = CFIndex
    cf.CFStringGetCString.argtypes = [CFRef, c_char_p, CFIndex, c_uint32]
    cf.CFStringGetCString.restype = c_ubyte
    cf.CFArrayGetCount.argtypes = [CFRef]
    cf.CFArrayGetCount.restype = CFIndex
    cf.CFArrayGetValueAtIndex.argtypes = [CFRef, CFIndex]
    cf.CFArrayGetValueAtIndex.restype = CFRef
    cf.CFDictionaryGetValue.argtypes = [CFRef, CFRef]
    cf.CFDictionaryGetValue.restype = CFRef
    cf.CFNumberGetValue.argtypes = [CFRef, c_long, c_void_p]
    cf.CFNumberGetValue.restype = c_ubyte
    cf.CFDictionaryCreate.argtypes = [
        CFRef, POINTER(CFRef), POINTER(CFRef), CFIndex, CFRef, CFRef,
    ]
    cf.CFDictionaryCreate.restype = CFRef

    # Display, window, permission, and input functions.
    cg.CGMainDisplayID.restype = c_uint32
    cg.CGDisplayBounds.argtypes = [c_uint32]
    cg.CGDisplayBounds.restype = CGRect
    cg.CGDisplayPixelsWide.argtypes = [c_uint32]
    cg.CGDisplayPixelsWide.restype = c_size_t
    cg.CGDisplayPixelsHigh.argtypes = [c_uint32]
    cg.CGDisplayPixelsHigh.restype = c_size_t
    cg.CGPreflightScreenCaptureAccess.restype = c_bool
    cg.CGRequestScreenCaptureAccess.restype = c_bool
    if hasattr(cg, 'CGPreflightPostEventAccess'):
        cg.CGPreflightPostEventAccess.restype = c_bool
    if hasattr(cg, 'CGRequestPostEventAccess'):
        cg.CGRequestPostEventAccess.restype = c_bool
    if hasattr(cg, 'CGPreflightListenEventAccess'):
        cg.CGPreflightListenEventAccess.restype = c_bool
    if hasattr(cg, 'CGRequestListenEventAccess'):
        cg.CGRequestListenEventAccess.restype = c_bool
    cg.CGEventCreate.argtypes = [CFRef]
    cg.CGEventCreate.restype = CFRef
    cg.CGEventGetLocation.argtypes = [CFRef]
    cg.CGEventGetLocation.restype = CGPoint
    cg.CGEventCreateMouseEvent.argtypes = [CFRef, c_uint32, CGPoint, c_uint32]
    cg.CGEventCreateMouseEvent.restype = CFRef
    cg.CGEventCreateKeyboardEvent.argtypes = [CFRef, c_uint16, c_bool]
    cg.CGEventCreateKeyboardEvent.restype = CFRef
    cg.CGEventCreateScrollWheelEvent.argtypes = [CFRef, c_uint32, c_uint32, c_int32]
    cg.CGEventCreateScrollWheelEvent.restype = CFRef
    cg.CGEventKeyboardSetUnicodeString.argtypes = [CFRef, CFIndex, POINTER(c_uint16)]
    cg.CGEventSetFlags.argtypes = [CFRef, c_uint64]
    cg.CGEventSetIntegerValueField.argtypes = [CFRef, c_uint32, c_int64]
    cg.CGEventPost.argtypes = [c_uint32, CFRef]
    cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
    cg.CGWindowListCopyWindowInfo.restype = CFRef
    cg.CGRectMakeWithDictionaryRepresentation.argtypes = [CFRef, POINTER(CGRect)]
    cg.CGRectMakeWithDictionaryRepresentation.restype = c_bool

    # AXUIElement
    ax.AXIsProcessTrusted.restype = c_ubyte
    ax.AXIsProcessTrustedWithOptions.argtypes = [CFRef]
    ax.AXIsProcessTrustedWithOptions.restype = c_ubyte
    ax.AXUIElementCreateApplication.argtypes = [c_int]
    ax.AXUIElementCreateApplication.restype = CFRef
    ax.AXUIElementCopyAttributeValue.argtypes = [CFRef, CFRef, POINTER(CFRef)]
    ax.AXUIElementCopyAttributeValue.restype = c_int
    ax.AXUIElementSetAttributeValue.argtypes = [CFRef, CFRef, CFRef]
    ax.AXUIElementSetAttributeValue.restype = c_int
    ax.AXUIElementPerformAction.argtypes = [CFRef, CFRef]
    ax.AXUIElementPerformAction.restype = c_int
    ax.AXUIElementCopyActionNames.argtypes = [CFRef, POINTER(CFRef)]
    ax.AXUIElementCopyActionNames.restype = c_int
    ax.AXUIElementSetMessagingTimeout.argtypes = [CFRef, ctypes.c_float]
    ax.AXUIElementSetMessagingTimeout.restype = c_int
    ax.AXValueGetValue.argtypes = [CFRef, c_uint32, c_void_p]
    ax.AXValueGetValue.restype = c_ubyte
    ax.AXValueCreate.argtypes = [c_uint32, c_void_p]
    ax.AXValueCreate.restype = CFRef


_configure_symbols()


_STRING_CACHE: dict[str, int] = {}


def _cf_string(value: str) -> CFRef:
    ptr = _STRING_CACHE.get(value)
    if ptr:
        return CFRef(ptr)
    made = cf.CFStringCreateWithCString(None, value.encode('utf-8'), CF_ENCODING_UTF8)
    if not made:
        raise RuntimeError(f'cannot create CFString for {value!r}')
    _STRING_CACHE[value] = int(made)
    return CFRef(made)


def _string_value(value: CFRef) -> str:
    if not value:
        return ''
    length = cf.CFStringGetLength(value)
    capacity = cf.CFStringGetMaximumSizeForEncoding(length, CF_ENCODING_UTF8) + 1
    buf = ctypes.create_string_buffer(max(1, capacity))
    if not cf.CFStringGetCString(value, buf, capacity, CF_ENCODING_UTF8):
        return ''
    return buf.value.decode('utf-8', 'replace')


def _number_value(value: CFRef) -> int:
    if not value:
        return 0
    out = c_int64()
    if not cf.CFNumberGetValue(value, CF_NUMBER_SINT64, byref(out)):
        return 0
    return int(out.value)


def _ax_copy(element: CFRef, attribute: str) -> Optional[int]:
    out = CFRef()
    error = ax.AXUIElementCopyAttributeValue(element, _cf_string(attribute), byref(out))
    return int(out.value) if error == 0 and out.value else None


def _ax_string(element: CFRef, attribute: str) -> str:
    value = _ax_copy(element, attribute)
    try:
        return _string_value(CFRef(value)) if value else ''
    finally:
        if value:
            cf.CFRelease(CFRef(value))


def _ax_geometry(element: CFRef, attribute: str, value_type: int):
    value = _ax_copy(element, attribute)
    try:
        if not value:
            return None
        target = CGPoint() if value_type == AX_VALUE_CGPOINT else CGSize()
        if not ax.AXValueGetValue(CFRef(value), value_type, byref(target)):
            return None
        if value_type == AX_VALUE_CGPOINT:
            return float(target.x), float(target.y)
        return float(target.width), float(target.height)
    finally:
        if value:
            cf.CFRelease(CFRef(value))


def _ax_set_geometry(element: CFRef, attribute: str, value_type: int, first: float, second: float) -> bool:
    target = CGPoint(first, second) if value_type == AX_VALUE_CGPOINT else CGSize(first, second)
    value = ax.AXValueCreate(value_type, byref(target))
    if not value:
        return False
    try:
        return ax.AXUIElementSetAttributeValue(element, _cf_string(attribute), value) == 0
    finally:
        cf.CFRelease(value)


def permission_status() -> dict[str, bool]:
    """Return macOS TCC status without requesting or opening anything."""
    screen = bool(cg.CGPreflightScreenCaptureAccess())
    post = bool(cg.CGPreflightPostEventAccess()) if hasattr(cg, 'CGPreflightPostEventAccess') else bool(ax.AXIsProcessTrusted())
    listen = bool(cg.CGPreflightListenEventAccess()) if hasattr(cg, 'CGPreflightListenEventAccess') else bool(ax.AXIsProcessTrusted())
    return {
        'screenCapture': screen,
        'accessibility': bool(ax.AXIsProcessTrusted()),
        'postEvent': post,
        'listenEvent': listen,
    }


def request_permissions() -> dict[str, bool]:
    """Explicitly ask macOS for capture/input/AX grants, then return preflights."""
    try:
        cg.CGRequestScreenCaptureAccess()
    except Exception:
        pass
    try:
        if hasattr(cg, 'CGRequestPostEventAccess'):
            cg.CGRequestPostEventAccess()
    except Exception:
        pass
    try:
        if hasattr(cg, 'CGRequestListenEventAccess'):
            cg.CGRequestListenEventAccess()
    except Exception:
        pass
    try:
        prompt_key = c_void_p.in_dll(ax, 'kAXTrustedCheckOptionPrompt').value
        true_value = c_void_p.in_dll(cf, 'kCFBooleanTrue').value
        keys = (CFRef * 1)(CFRef(prompt_key))
        values = (CFRef * 1)(CFRef(true_value))
        options = cf.CFDictionaryCreate(None, keys, values, 1, None, None)
        if options:
            try:
                ax.AXIsProcessTrustedWithOptions(options)
            finally:
                cf.CFRelease(options)
    except Exception:
        pass
    return permission_status()


def require_input_permission() -> None:
    status = permission_status()
    if not (status['accessibility'] and status['postEvent']):
        raise RuntimeError(
            'macOS Accessibility input permission is missing; run '
            '`computerctrl authorize`, approve ComputerCTRL/Python in System '
            'Settings > Privacy & Security > Accessibility, then restart the client.'
        )


def display_size() -> tuple[int, int]:
    display = cg.CGMainDisplayID()
    bounds = cg.CGDisplayBounds(display)
    # CGEvent and AX use the bounds coordinate space. On common Retina modes it
    # matches screencapture pixels; using bounds keeps input mapping authoritative.
    return int(round(bounds.size.width)), int(round(bounds.size.height))


def cursor_position() -> tuple[int, int]:
    event = cg.CGEventCreate(None)
    if not event:
        return 0, 0
    try:
        point = cg.CGEventGetLocation(event)
        return int(round(point.x)), int(round(point.y))
    finally:
        cf.CFRelease(event)


_MOUSE_EVENTS = {
    'left': (0, 1, 2, 6),
    'right': (1, 3, 4, 7),
    'middle': (2, 25, 26, 27),
}
K_CG_HID_EVENT_TAP = 0
K_CG_MOUSE_MOVED = 5
K_CG_MOUSE_EVENT_CLICK_STATE = 1
K_CG_SCROLL_EVENT_UNIT_LINE = 1


def _post(event: CFRef) -> None:
    if not event:
        raise RuntimeError('CoreGraphics could not create an input event')
    try:
        cg.CGEventPost(K_CG_HID_EVENT_TAP, event)
    finally:
        cf.CFRelease(event)


def move(x: int, y: int) -> None:
    require_input_permission()
    _post(cg.CGEventCreateMouseEvent(None, K_CG_MOUSE_MOVED, CGPoint(int(x), int(y)), 0))


def mouse_button(x: int, y: int, button: str, down: bool, click_state: int = 1) -> None:
    require_input_permission()
    button_number, down_type, up_type, _drag_type = _MOUSE_EVENTS[button]
    event = cg.CGEventCreateMouseEvent(
        None, down_type if down else up_type, CGPoint(int(x), int(y)), button_number,
    )
    if event:
        cg.CGEventSetIntegerValueField(event, K_CG_MOUSE_EVENT_CLICK_STATE, int(click_state))
    _post(event)


def click(x: int, y: int, button: str = 'left', double: bool = False, hold_s: float = 0.02) -> None:
    move(x, y)
    count = 2 if double else 1
    for index in range(count):
        state = index + 1 if double else 1
        mouse_button(x, y, button, True, state)
        time.sleep(max(0.0, hold_s))
        mouse_button(x, y, button, False, state)
        if index + 1 < count:
            time.sleep(0.08)


def drag(x1: int, y1: int, x2: int, y2: int, steps: int = 16, step_s: float = 0.012, dnd: bool = False) -> None:
    require_input_permission()
    move(x1, y1)
    mouse_button(x1, y1, 'left', True)
    if dnd:
        time.sleep(0.15)
    try:
        button_number, _down, _up, drag_type = _MOUSE_EVENTS['left']
        for index in range(1, max(2, steps) + 1):
            x = round(x1 + (x2 - x1) * index / steps)
            y = round(y1 + (y2 - y1) * index / steps)
            _post(cg.CGEventCreateMouseEvent(None, drag_type, CGPoint(x, y), button_number))
            time.sleep(step_s)
        if dnd:
            time.sleep(0.35)
    finally:
        mouse_button(x2, y2, 'left', False)


def scroll(amount: int) -> None:
    require_input_permission()
    for _ in range(abs(int(amount))):
        delta = 1 if int(amount) > 0 else -1
        _post(cg.CGEventCreateScrollWheelEvent(None, K_CG_SCROLL_EVENT_UNIT_LINE, 1, delta))


# Apple virtual keycodes for an ANSI keyboard. CGEvent flags make chords
# layout-independent for shortcuts; printable text uses Unicode events below.
KEYCODES = {
    'a': 0, 's': 1, 'd': 2, 'f': 3, 'h': 4, 'g': 5, 'z': 6, 'x': 7,
    'c': 8, 'v': 9, 'b': 11, 'q': 12, 'w': 13, 'e': 14, 'r': 15,
    'y': 16, 't': 17, '1': 18, '2': 19, '3': 20, '4': 21, '6': 22,
    '5': 23, '=': 24, '9': 25, '7': 26, '-': 27, '8': 28, '0': 29,
    ']': 30, 'o': 31, 'u': 32, '[': 33, 'i': 34, 'p': 35, 'return': 36,
    'enter': 36, 'l': 37, 'j': 38, "'": 39, 'k': 40, ';': 41, '\\': 42,
    ',': 43, '/': 44, 'n': 45, 'm': 46, '.': 47, 'tab': 48, 'space': 49,
    '`': 50, 'backspace': 51, 'delete': 117, 'escape': 53, 'command': 55,
    'cmd': 55, 'shift': 56, 'capslock': 57, 'option': 58, 'alt': 58,
    'control': 59, 'ctrl': 59, 'rightshift': 60, 'rightoption': 61,
    'rightcontrol': 62, 'fn': 63, 'f17': 64, 'volumeup': 72,
    'volumedown': 73, 'mute': 74, 'f18': 79, 'f19': 80, 'f20': 90,
    'f5': 96, 'f6': 97, 'f7': 98, 'f3': 99, 'f8': 100, 'f9': 101,
    'f11': 103, 'f13': 105, 'f16': 106, 'f14': 107, 'f10': 109,
    'f12': 111, 'f15': 113, 'help': 114, 'home': 115, 'pageup': 116,
    'end': 119, 'f2': 120, 'pagedown': 121, 'f1': 122, 'left': 123,
    'right': 124, 'down': 125, 'up': 126,
}
MODIFIER_FLAGS = {
    'shift': 1 << 17,
    'ctrl': 1 << 18,
    'control': 1 << 18,
    'alt': 1 << 19,
    'option': 1 << 19,
    'cmd': 1 << 20,
    'command': 1 << 20,
    'super': 1 << 20,
    'meta': 1 << 20,
}


def key(sequence: str) -> None:
    require_input_permission()
    # Accept xdotool-style ctrl+l and mac-native cmd+l. A literal plus key can
    # still be typed with ``type``/``paste``.
    parts = [part.strip().lower() for part in str(sequence).split('+') if part.strip()]
    if not parts:
        return
    target = parts[-1]
    aliases = {'esc': 'escape', 'backspace': 'backspace', 'spacebar': 'space'}
    target = aliases.get(target, target)
    if len(target) == 1:
        target = target.lower()
    keycode = KEYCODES.get(target)
    if keycode is None:
        raise ValueError(f'unsupported macOS key name: {parts[-1]}')
    flags = 0
    for modifier in parts[:-1]:
        if modifier not in MODIFIER_FLAGS:
            raise ValueError(f'unsupported macOS modifier: {modifier}')
        flags |= MODIFIER_FLAGS[modifier]
    down = cg.CGEventCreateKeyboardEvent(None, keycode, True)
    up = cg.CGEventCreateKeyboardEvent(None, keycode, False)
    if down:
        cg.CGEventSetFlags(down, flags)
    if up:
        cg.CGEventSetFlags(up, flags)
    _post(down)
    time.sleep(0.012)
    _post(up)


def type_text(text: str, delay_s: float = 0.0) -> None:
    require_input_permission()
    # One Unicode scalar at a time keeps event payloads small and lets human
    # mode pace naturally. UTF-16 handles non-BMP emoji as surrogate pairs.
    for character in text:
        encoded = character.encode('utf-16-le')
        units = len(encoded) // 2
        payload = (c_uint16 * units).from_buffer_copy(encoded)
        down = cg.CGEventCreateKeyboardEvent(None, 0, True)
        up = cg.CGEventCreateKeyboardEvent(None, 0, False)
        if down:
            cg.CGEventKeyboardSetUnicodeString(down, units, payload)
        if up:
            cg.CGEventKeyboardSetUnicodeString(up, units, payload)
        _post(down)
        _post(up)
        if delay_s > 0:
            time.sleep(delay_s)


_WINDOW_KEYS = {
    name: _cf_string(name) for name in (
        'kCGWindowNumber', 'kCGWindowOwnerName', 'kCGWindowName',
        'kCGWindowBounds', 'kCGWindowLayer', 'kCGWindowOwnerPID',
    )
}


def windows() -> list[dict[str, Any]]:
    """Return visible, normal-layer Quartz windows in front-to-back order."""
    # kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements
    listing = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
    if not listing:
        return []
    result = []
    try:
        for index in range(cf.CFArrayGetCount(listing)):
            item = cf.CFArrayGetValueAtIndex(listing, index)
            get = lambda name: cf.CFDictionaryGetValue(item, _WINDOW_KEYS[name])
            if _number_value(get('kCGWindowLayer')) != 0:
                continue
            rect = CGRect()
            if not cg.CGRectMakeWithDictionaryRepresentation(get('kCGWindowBounds'), byref(rect)):
                continue
            width, height = int(round(rect.size.width)), int(round(rect.size.height))
            if width <= 1 or height <= 1:
                continue
            owner = _string_value(get('kCGWindowOwnerName'))
            title = _string_value(get('kCGWindowName'))
            if not owner and not title:
                continue
            result.append({
                'id': str(_number_value(get('kCGWindowNumber'))),
                'pid': _number_value(get('kCGWindowOwnerPID')),
                'owner': owner,
                'name': (title or owner)[:200],
                'title': title[:200],
                'x': int(round(rect.origin.x)),
                'y': int(round(rect.origin.y)),
                'w': width,
                'h': height,
            })
    finally:
        cf.CFRelease(listing)
    return result


def resolve_window(ref: Any) -> Optional[dict[str, Any]]:
    query = str(ref).lower()
    candidates = windows()
    exact = next((item for item in candidates if item['id'] == str(ref)), None)
    if exact:
        return exact
    return next(
        (item for item in candidates if query in item['name'].lower() or query in item['owner'].lower()),
        None,
    )


def describe(x: int, y: int) -> Optional[dict[str, Any]]:
    for item in windows():
        if item['x'] <= int(x) <= item['x'] + item['w'] and item['y'] <= int(y) <= item['y'] + item['h']:
            return item
    return None


def _frontmost_pid() -> Optional[int]:
    # Quartz returns normal-layer windows front-to-back. This avoids requiring
    # a third macOS Automation/Apple Events grant merely to discover focus.
    listing = windows()
    return int(listing[0]['pid']) if listing else None


def _activate_pid(pid: int) -> bool:
    app = ax.AXUIElementCreateApplication(int(pid))
    if not app:
        return False
    try:
        true_value = c_void_p.in_dll(cf, 'kCFBooleanTrue').value
        return ax.AXUIElementSetAttributeValue(
            app, _cf_string('AXFrontmost'), CFRef(true_value),
        ) == 0
    finally:
        cf.CFRelease(app)


def _window_element(item: dict[str, Any]) -> Optional[int]:
    app = ax.AXUIElementCreateApplication(int(item['pid']))
    if not app:
        return None
    try:
        ax.AXUIElementSetMessagingTimeout(app, ctypes.c_float(0.7))
        array = _ax_copy(app, 'AXWindows')
        if not array:
            return None
        selected = None
        try:
            for index in range(cf.CFArrayGetCount(CFRef(array))):
                child = cf.CFArrayGetValueAtIndex(CFRef(array), index)
                title = _ax_string(child, 'AXTitle')
                if selected is None:
                    selected = child
                if item.get('title') and title == item['title']:
                    selected = child
                    break
            if selected:
                cf.CFRetain(selected)
        finally:
            # AX children are retained by their containing array, so retain the
            # selected element before releasing that array.
            cf.CFRelease(CFRef(array))
        return int(selected) if selected else None
    finally:
        cf.CFRelease(app)


# Configure CFRetain after helper declaration to keep the main symbol block tidy.
cf.CFRetain.argtypes = [CFRef]
cf.CFRetain.restype = CFRef


def _with_window(ref: Any, operation):
    require_input_permission()
    item = resolve_window(ref)
    if not item:
        return None
    element = _window_element(item)
    if not element:
        return None
    try:
        operation(CFRef(element), item)
        return item['id']
    finally:
        cf.CFRelease(CFRef(element))


def activate(ref: Any):
    def operation(element, item):
        _activate_pid(item['pid'])
        ax.AXUIElementPerformAction(element, _cf_string('AXRaise'))
    return _with_window(ref, operation)


def move_window(ref: Any, x: int, y: int):
    return _with_window(
        ref, lambda element, _item: _ax_set_geometry(element, 'AXPosition', AX_VALUE_CGPOINT, int(x), int(y)),
    )


def size_window(ref: Any, width: int, height: int):
    return _with_window(
        ref, lambda element, _item: _ax_set_geometry(element, 'AXSize', AX_VALUE_CGSIZE, int(width), int(height)),
    )


def close_window(ref: Any):
    def operation(element, _item):
        button = _ax_copy(element, 'AXCloseButton')
        if not button:
            return
        try:
            ax.AXUIElementPerformAction(CFRef(button), _cf_string('AXPress'))
        finally:
            cf.CFRelease(CFRef(button))
    return _with_window(ref, operation)


ROLE_MAP = {
    'AXButton': 'push button',
    'AXCheckBox': 'check box',
    'AXRadioButton': 'radio button',
    'AXPopUpButton': 'combo box',
    'AXComboBox': 'combo box',
    'AXMenuItem': 'menu item',
    'AXMenuBarItem': 'menu item',
    'AXLink': 'link',
    'AXTabGroup': 'tab',
    'AXTextField': 'entry',
    'AXTextArea': 'text',
    'AXStaticText': 'label',
    'AXSlider': 'slider',
    'AXIncrementor': 'spin button',
    'AXImage': 'icon',
    'AXDisclosureTriangle': 'toggle button',
    'AXRow': 'list item',
    'AXCell': 'list item',
    'AXHeading': 'heading',
}
INTERACTIVE_AX_ROLES = {
    'AXButton', 'AXCheckBox', 'AXRadioButton', 'AXPopUpButton', 'AXComboBox',
    'AXMenuItem', 'AXMenuBarItem', 'AXLink', 'AXTabGroup', 'AXTextField',
    'AXSlider', 'AXIncrementor', 'AXDisclosureTriangle',
}
NAMED_AX_ROLES = set(ROLE_MAP) | {'AXWindow'}


def accessibility_marks(screen_w: Optional[int] = None, screen_h: Optional[int] = None,
                        host_rects_out: Optional[list] = None,
                        pid: Optional[int] = None) -> list[dict[str, Any]]:
    """Walk one application's AX tree into ComputerCTRL mark records.

    Defaults to the frontmost Quartz window owner; ``pid`` supports read-only
    window-scoped scans without activating the target application.
    """
    if not ax.AXIsProcessTrusted():
        return []
    pid = int(pid) if pid is not None else _frontmost_pid()
    if not pid:
        return []
    root = ax.AXUIElementCreateApplication(pid)
    if not root:
        return []
    width = int(screen_w or display_size()[0])
    height = int(screen_h or display_size()[1])
    marks: list[dict[str, Any]] = []
    hosts = host_rects_out if host_rects_out is not None else []
    try:
        ax.AXUIElementSetMessagingTimeout(root, ctypes.c_float(0.35))

        def walk(element: CFRef, path: list[int], depth: int = 0) -> None:
            if depth > 45 or len(marks) >= 500:
                return
            role_ax = _ax_string(element, 'AXRole')
            title = _ax_string(element, 'AXTitle').strip()
            description = _ax_string(element, 'AXDescription').strip()
            value = _ax_string(element, 'AXValue').strip() if role_ax in ('AXStaticText', 'AXTextField') else ''
            name = title or description or value
            position = _ax_geometry(element, 'AXPosition', AX_VALUE_CGPOINT)
            size = _ax_geometry(element, 'AXSize', AX_VALUE_CGSIZE)
            if role_ax == 'AXWindow' and name and position and size:
                label = name.lower()
                if any(part in label for part in (
                    'grok', 'claude', 'computerctrl', 'computer-use', 'codex', 'cursor', 'chatgpt',
                )):
                    hosts.append((int(position[0]), int(position[1]), int(size[0]), int(size[1])))
                    return
            mapped = ROLE_MAP.get(role_ax)
            if mapped and position and size:
                x, y = int(round(position[0])), int(round(position[1]))
                w, h = int(round(size[0])), int(round(size[1]))
                visible = w > 0 and h > 0 and x + w >= 0 and y + h >= 0 and x < width and y < height
                should_keep = role_ax in INTERACTIVE_AX_ROLES or (role_ax in NAMED_AX_ROLES and bool(name))
                if visible and should_keep:
                    marks.append({
                        'text': name or mapped,
                        'role': mapped,
                        'x': x, 'y': y, 'w': w, 'h': h,
                        'cx': x + w // 2, 'cy': y + h // 2,
                        'conf': 100, 'src': 'a11y', 'apath': path,
                        'native': 'macos', 'pid': pid,
                    })
            children = _ax_copy(element, 'AXChildren')
            if not children:
                return
            try:
                count = min(200, cf.CFArrayGetCount(CFRef(children)))
                for index in range(count):
                    walk(cf.CFArrayGetValueAtIndex(CFRef(children), index), path + [index], depth + 1)
                    if len(marks) >= 500:
                        break
            finally:
                cf.CFRelease(CFRef(children))

        walk(root, [])
    finally:
        cf.CFRelease(root)
    return marks


def action_by_path(pid: int, path: list[int], role: str, name: str) -> Optional[str]:
    """Revisit an AX mark and invoke AXPress, failing closed if the tree shifted."""
    if not ax.AXIsProcessTrusted():
        return None
    element = ax.AXUIElementCreateApplication(int(pid))
    if not element:
        return None
    owned = [element]
    try:
        for index in path:
            children = _ax_copy(element, 'AXChildren')
            if not children:
                return None
            try:
                if int(index) < 0 or int(index) >= cf.CFArrayGetCount(CFRef(children)):
                    return None
                child = cf.CFArrayGetValueAtIndex(CFRef(children), int(index))
                cf.CFRetain(child)
                owned.append(child)
                element = child
            finally:
                cf.CFRelease(CFRef(children))
        mapped = ROLE_MAP.get(_ax_string(element, 'AXRole'))
        actual_name = (
            _ax_string(element, 'AXTitle').strip()
            or _ax_string(element, 'AXDescription').strip()
            or mapped or ''
        )
        if mapped != role or actual_name != name:
            return None
        actions = CFRef()
        if ax.AXUIElementCopyActionNames(element, byref(actions)) != 0 or not actions.value:
            return None
        try:
            available = [
                _string_value(cf.CFArrayGetValueAtIndex(actions, index))
                for index in range(cf.CFArrayGetCount(actions))
            ]
        finally:
            cf.CFRelease(actions)
        preferred = next((item for item in ('AXPress', 'AXPick', 'AXConfirm') if item in available), None)
        if not preferred:
            return None
        return preferred if ax.AXUIElementPerformAction(element, _cf_string(preferred)) == 0 else None
    finally:
        for item in reversed(owned):
            cf.CFRelease(item)


# ---- signed macOS app transport -------------------------------------------
#
# Keep the direct ctypes implementation above as a development fallback.  The
# production MCP path sets COMPUTERCTRL_MACOS_TRANSPORT=app, so TCC-protected
# calls execute inside ComputerCTRL.app and permissions attach to its stable
# bundle identity rather than Python or whichever agent launched the adapter.

_direct_permission_status = permission_status
_direct_request_permissions = request_permissions
_direct_display_size = display_size
_direct_cursor_position = cursor_position
_direct_move = move
_direct_click = click
_direct_drag = drag
_direct_scroll = scroll
_direct_key = key
_direct_type_text = type_text
_direct_windows = windows
_direct_activate = activate
_direct_move_window = move_window
_direct_size_window = size_window
_direct_close_window = close_window
_direct_accessibility_marks = accessibility_marks
_direct_action_by_path = action_by_path


def _app_client():
    import macos_app_client
    return macos_app_client


def _uses_app() -> bool:
    return _app_client().should_use_app()


def transport_status() -> dict[str, Any]:
    client = _app_client()
    mode = client.transport_mode()
    if mode == 'direct':
        return {'mode': 'direct', 'connected': False, 'privilegeOwner': 'python'}
    try:
        status = client.status()
        return {
            'mode': 'app', 'connected': True, 'privilegeOwner': 'ComputerCTRL.app',
            **status,
        }
    except client.MacOSAppError as error:
        return {
            'mode': 'app' if mode == 'app' else 'auto',
            'connected': False,
            'privilegeOwner': 'ComputerCTRL.app' if mode == 'app' else 'python',
            'error': {'code': error.code, 'message': str(error)},
        }


def permission_status() -> dict[str, bool]:
    if _uses_app():
        status = _app_client().status()
        permissions = status.get('permissions')
        if not isinstance(permissions, dict):
            raise RuntimeError('ComputerCTRL.app returned no permission status')
        return {key: bool(permissions.get(key)) for key in (
            'screenCapture', 'accessibility', 'postEvent', 'listenEvent',
        )}
    return _direct_permission_status()


def request_permissions() -> dict[str, bool]:
    if _uses_app():
        result = _app_client().call('authorize')
        permissions = result.get('permissions')
        if not isinstance(permissions, dict):
            raise RuntimeError('ComputerCTRL.app returned no authorization status')
        return {key: bool(permissions.get(key)) for key in (
            'screenCapture', 'accessibility', 'postEvent', 'listenEvent',
        )}
    return _direct_request_permissions()


def end_app_session() -> dict[str, Any]:
    if not _uses_app():
        return {'released': False, 'transport': 'direct'}
    return _app_client().call('endSession', timeout=5.0)


def app_computer_actions(actions: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Use the privileged host's one-request action batch when available.

    ``None`` means direct-development transport is active and the caller should
    execute the already validated actions through the local backend instead.
    """
    if not _uses_app():
        return None
    return _app_client().call('computerActions', {'actions': actions}, timeout=120.0)


def display_size() -> tuple[int, int]:
    if _uses_app():
        result = _app_client().call('displaySize', timeout=5.0)
        return int(result['width']), int(result['height'])
    return _direct_display_size()


def cursor_position() -> tuple[int, int]:
    if _uses_app():
        result = _app_client().call('cursor', timeout=5.0)
        return int(result['x']), int(result['y'])
    return _direct_cursor_position()


def capture_screen(out: str, region: Optional[tuple[int, int, int, int]] = None,
                   window_id: Optional[Any] = None) -> bool:
    """Capture through ComputerCTRL.app, or use screencapture in direct mode."""
    import os
    import subprocess
    if _uses_app():
        params: dict[str, Any] = {'path': os.path.abspath(out)}
        if region is not None:
            x, y, width, height = (int(item) for item in region)
            params['region'] = {'x': x, 'y': y, 'width': width, 'height': height}
        if window_id is not None:
            params['windowId'] = int(window_id)
        _app_client().call('capture', params)
        return os.path.exists(out) and os.path.getsize(out) > 0
    args = ['/usr/sbin/screencapture', '-x', '-t', 'png']
    if window_id is not None:
        args += ['-o', '-l', str(window_id)]
    elif region is not None:
        x, y, width, height = (int(item) for item in region)
        args += ['-R', f'{x},{y},{width},{height}']
    else:
        args += ['-m']
    args.append(out)
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return result.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0


def move(x: int, y: int) -> None:
    if _uses_app():
        _app_client().call('move', {'x': int(x), 'y': int(y)})
        return
    _direct_move(x, y)


def click(x: int, y: int, button: str = 'left', double: bool = False, hold_s: float = 0.02) -> None:
    if _uses_app():
        _app_client().call('click', {
            'x': int(x), 'y': int(y), 'button': str(button),
            'double': bool(double), 'holdSeconds': float(hold_s),
        })
        return
    _direct_click(x, y, button, double, hold_s)


def drag(x1: int, y1: int, x2: int, y2: int, steps: int = 16,
         step_s: float = 0.012, dnd: bool = False) -> None:
    if _uses_app():
        _app_client().call('drag', {
            'x1': int(x1), 'y1': int(y1), 'x2': int(x2), 'y2': int(y2),
            'steps': int(steps), 'stepSeconds': float(step_s), 'dragAndDrop': bool(dnd),
        })
        return
    _direct_drag(x1, y1, x2, y2, steps, step_s, dnd)


def scroll(amount: int) -> None:
    if _uses_app():
        _app_client().call('scroll', {'amount': int(amount)})
        return
    _direct_scroll(amount)


def key(sequence: str) -> None:
    if _uses_app():
        _app_client().call('key', {'sequence': str(sequence)})
        return
    _direct_key(sequence)


def type_text(text: str, delay_s: float = 0.0) -> None:
    if _uses_app():
        _app_client().call('type', {'text': str(text), 'delaySeconds': float(delay_s)})
        return
    _direct_type_text(text, delay_s)


def windows() -> list[dict[str, Any]]:
    if _uses_app():
        result = _app_client().call('windows', timeout=5.0)
        listing = result.get('windows')
        return listing if isinstance(listing, list) else []
    return _direct_windows()


def activate(ref: Any):
    if _uses_app():
        return _app_client().call('activateWindow', {'ref': ref}).get('id')
    return _direct_activate(ref)


def move_window(ref: Any, x: int, y: int):
    if _uses_app():
        return _app_client().call('moveWindow', {'ref': ref, 'x': int(x), 'y': int(y)}).get('id')
    return _direct_move_window(ref, x, y)


def size_window(ref: Any, width: int, height: int):
    if _uses_app():
        return _app_client().call('sizeWindow', {
            'ref': ref, 'width': int(width), 'height': int(height),
        }).get('id')
    return _direct_size_window(ref, width, height)


def close_window(ref: Any):
    if _uses_app():
        return _app_client().call('closeWindow', {'ref': ref}).get('id')
    return _direct_close_window(ref)


def accessibility_marks(screen_w: Optional[int] = None, screen_h: Optional[int] = None,
                        host_rects_out: Optional[list] = None,
                        pid: Optional[int] = None) -> list[dict[str, Any]]:
    if _uses_app():
        params: dict[str, Any] = {}
        if screen_w is not None:
            params['width'] = int(screen_w)
        if screen_h is not None:
            params['height'] = int(screen_h)
        if pid is not None:
            params['pid'] = int(pid)
        result = _app_client().call('accessibilityMarks', params)
        marks = result.get('marks') if isinstance(result.get('marks'), list) else []
        for mark in marks:
            if isinstance(mark, dict):
                mark['native'] = 'macos'
        if host_rects_out is not None:
            for rect in result.get('hostRects') or []:
                if isinstance(rect, list) and len(rect) == 4:
                    host_rects_out.append(tuple(int(item) for item in rect))
        return marks
    return _direct_accessibility_marks(screen_w, screen_h, host_rects_out, pid)


def vision_ocr_marks(path: str) -> Optional[list[dict[str, Any]]]:
    """Return signed-host Apple Vision OCR, or ``None`` in direct dev mode."""
    if not _uses_app():
        return None
    result = _app_client().call('visionOCR', {'path': os.path.abspath(path)}, timeout=120.0)
    marks = result.get('marks')
    return marks if isinstance(marks, list) else []


def action_by_path(pid: int, path: list[int], role: str, name: str) -> Optional[str]:
    if _uses_app():
        result = _app_client().call('actionByPath', {
            'pid': int(pid), 'path': [int(item) for item in path],
            'role': str(role), 'name': str(name),
        })
        action = result.get('action')
        return str(action) if action else None
    return _direct_action_by_path(pid, path, role, name)
