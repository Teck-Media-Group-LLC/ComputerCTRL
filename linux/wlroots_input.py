"""Wayland virtual input, with standalone ScreenCast or logical-scale grim.

Bindings in computerctrl_protocols are generated during the Nix build. This
module shares Remote's authenticated daemon, leases, HUD and kill latch.
"""
import io
import math
import os
import subprocess
import sys
import time

from wlroots_protocol import (MODIFIERS, REQUIRED_GLOBALS, absolute_motion,
                              chord_symbols, generate_keymap, layout_extent,
                              output_rectangle, unicode_keysym)
from wayland_input import Remote, GLib, BUS, PORTAL, _portal_token, kill_latched


def timestamp():
    return int(time.monotonic() * 1000) & 0xffffffff


class CaptureConsentDenied(RuntimeError):
    pass


class WaylandClient:
    def __init__(self):
        try:
            from pywayland.client import Display
            from computerctrl_protocols.wayland import WlSeat, WlOutput
            from computerctrl_protocols.wlr_virtual_pointer_unstable_v1 import ZwlrVirtualPointerManagerV1
            from computerctrl_protocols.virtual_keyboard_unstable_v1 import ZwpVirtualKeyboardManagerV1
            from computerctrl_protocols.xdg_output_unstable_v1 import ZxdgOutputManagerV1
        except ImportError as exc:
            raise RuntimeError('wlroots needs pywayland and build-generated computerctrl_protocols bindings') from exc
        self.display = Display()
        self.display.connect()
        self.registry = self.display.get_registry()
        self.globals = set()
        self.outputs = {}
        self.seat = self.pointer_manager = self.keyboard_manager = self.xdg_manager = None
        self.pointer = self.keyboard = None
        self.held = set()
        self.seat_lost = False
        interfaces = {i.name: i for i in (WlSeat, WlOutput, ZwlrVirtualPointerManagerV1,
                                         ZwpVirtualKeyboardManagerV1, ZxdgOutputManagerV1)}

        def global_added(registry, name, interface, version):
            self.globals.add(interface)
            cls = interfaces.get(interface)
            if cls is None: return
            if interface == WlSeat.name and self.seat is not None: return
            proxy = registry.bind(name, cls, min(version, cls.version))
            if interface == WlSeat.name:
                self.seat = proxy
                self.seat_name = name
            elif interface == ZwlrVirtualPointerManagerV1.name: self.pointer_manager = proxy
            elif interface == ZwpVirtualKeyboardManagerV1.name: self.keyboard_manager = proxy
            elif interface == ZxdgOutputManagerV1.name: self.xdg_manager = proxy
            else:
                output = {'proxy': proxy, 'scale': 1, 'transform': 0}
                self.outputs[name] = output
                def geometry(_, x, y, pw, ph, subpixel, make, model, transform):
                    output.update(position=(x, y), transform=transform)
                def mode(_, flags, width, height, refresh):
                    if flags & 1: output['mode'] = (width, height)
                proxy.dispatcher['geometry'] = geometry
                proxy.dispatcher['mode'] = mode
                proxy.dispatcher['scale'] = lambda _, scale: output.update(scale=scale)
                if min(version, cls.version) >= 4:
                    proxy.dispatcher['name'] = lambda _, label: output.update(name=label)

        def removed(_, name):
            self.outputs.pop(name, None)
            if name == getattr(self, 'seat_name', None):
                # CFFI dispatch callbacks cannot propagate Python exceptions
                # reliably. Surface this at the next synchronous boundary.
                self.seat_lost = True
        self.registry.dispatcher['global'] = global_added
        self.registry.dispatcher['global_remove'] = removed
        try:
            self.display.roundtrip()
            self.sync_layout()
        except Exception:
            self.close()
            raise

    def sync_layout(self):
        self.display.roundtrip()
        if self.seat_lost:
            raise RuntimeError('The selected Wayland seat disappeared; restart screen access')
        if self.xdg_manager:
            for output in self.outputs.values():
                if 'xdg' in output: continue
                xdg = self.xdg_manager.get_xdg_output(output['proxy'])
                output['xdg'] = xdg
                xdg.dispatcher['logical_position'] = lambda _, x, y, o=output: o.update(logical_position=(x, y))
                xdg.dispatcher['logical_size'] = lambda _, w, h, o=output: o.update(logical_size=(w, h))
                xdg.dispatcher['name'] = lambda _, name, o=output: o.update(name=name)
            self.display.roundtrip()
        return layout_extent(self.outputs.values())

    def create_devices(self):
        missing = REQUIRED_GLOBALS - self.globals
        if missing or not self.seat:
            raise RuntimeError('Compositor needs virtual pointer, virtual keyboard and a Wayland seat')
        # No output association: motion_absolute spans the entire output layout.
        self.pointer = self.pointer_manager.create_virtual_pointer(self.seat)
        self.keyboard = self.keyboard_manager.create_virtual_keyboard(self.seat)
        self.display.roundtrip()

    def upload_keymap(self, symbols):
        if self.held:
            raise RuntimeError('Cannot replace a keymap while keys are held')
        text, codes = generate_keymap(symbols)
        payload = text.encode('ascii')
        fd = os.memfd_create('computerctrl-keymap', os.MFD_CLOEXEC)
        try:
            with os.fdopen(os.dup(fd), 'wb') as stream:
                stream.write(payload)
            os.lseek(fd, 0, os.SEEK_SET)
            self.keyboard.keymap(1, fd, len(payload))  # XKB_V1; includes trailing NUL
            self.keyboard.modifiers(0, 0, 0, 0)
            self.display.roundtrip()
        finally:
            os.close(fd)
        self.codes = codes

    def key(self, symbol, pressed):
        self.keyboard.key(timestamp(), self.codes[symbol], int(pressed))
        if pressed: self.held.add(symbol)
        else: self.held.discard(symbol)
        mask = sum(mask for symbol, (_, mask) in MODIFIERS.items() if symbol in self.held)
        self.keyboard.modifiers(mask, 0, 0, 0)
        self.display.roundtrip()

    def close(self):
        # Destroying virtual devices releases any remaining held input in wlroots.
        for device in (self.keyboard, self.pointer):
            if device:
                try: device.destroy()
                except Exception: pass
        try: self.display.flush()
        except Exception: pass
        self.display.disconnect()


class GrimFrames:
    """On-demand capture in logical pixels, including negative-origin outputs."""
    def __init__(self, rectangle):
        self.rectangle = rectangle
        self.running = True
        self.last_at = None
        self.count = 0
        self.error = None

    def stop(self): self.running = False
    def touch(self, **kwargs): pass

    def meta(self):
        return {'source': 'grim', 'running': self.running, 'width': self.rectangle[2],
                'height': self.rectangle[3], 'hasFrame': bool(self.count), 'frames': self.count,
                'ageMs': int((time.monotonic()-self.last_at)*1000) if self.last_at else None,
                'error': self.error, 'captureMode': 'on-demand'}

    def _capture(self):
        from PIL import Image
        x, y, w, h = self.rectangle
        result = subprocess.run(['grim', '-s', '1', '-g', f'{x},{y} {w}x{h}', '-'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if result.returncode:
            raise RuntimeError('grim failed: ' + result.stderr.decode(errors='replace').strip())
        picture = Image.open(io.BytesIO(result.stdout)).convert('RGB')
        if picture.size != (w, h):
            raise RuntimeError(f'grim capture size {picture.size} differs from logical layout {(w, h)}')
        self.last_at = time.monotonic()
        self.count += 1
        self.error = None
        return picture

    def request_fresh(self, timeout=1.5):
        try:
            self._capture()
            return True
        except Exception as exc:
            self.error = str(exc)
            return False

    def save_png(self, path, *, mask_hud=True, center=None, crop_size=None):
        try:
            picture = self._capture()
            w, h = picture.size
            masked = False
            if mask_hud and os.environ.get('COMPUTERCTRL_MASK_HUD', '1') not in ('0', 'false', 'no', 'off'):
                from stream_frame import _mask_hud_region
                from PIL import Image
                rgb, masked = _mask_hud_region(picture.tobytes(), w, h)
                picture = Image.frombytes('RGB', (w, h), rgb)
            region = None
            if center is not None:
                x, y = map(int, center)
                cw, ch = map(int, crop_size)
                if not (0 <= x < w and 0 <= y < h and 64 <= cw <= 1024 and 64 <= ch <= 1024):
                    raise ValueError('Invalid screenshot region')
                left, top = max(0, x-cw//2), max(0, y-ch//2)
                right, bottom = min(w, x+(cw+1)//2), min(h, y+(ch+1)//2)
                region = [left, top, right-left, bottom-top]
                picture = picture.crop((left, top, right, bottom))
            os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                picture.save(stream, format='PNG')
            return {**self.meta(), 'ok': True, 'path': path, 'width': picture.width,
                    'height': picture.height, 'screenSize': [w, h], 'region': region,
                    'ageMs': 0, 'bytes': os.path.getsize(path), 'hudMasked': masked}
        except Exception as exc:
            self.error = str(exc)
            return {'ok': False, 'error': str(exc)}


class WlrootsRemote(Remote):
    input_backend = 'wlroots'

    def __init__(self, client=None):
        super().__init__()
        self.client = client or WaylandClient()
        self.capture_backend = None
        self.layout_signature = None

    def _signature(self):
        return sorted((name, output_rectangle(o)) for name, o in self.client.outputs.items())

    def start(self):
        from accessibility_health import status
        self.accessibility_setup = status(enable=True)
        try:
            self.extent = self.client.sync_layout()
            self.layout_signature = self._signature()
            self.client.create_devices()
            self.viewport = self.extent
            sys.stderr.write('ComputerCTRL: this compositor grants wlroots input without a consent prompt (like X11).\n')
            if BUS is not None:
                try:
                    self._start_screencast()
                except CaptureConsentDenied:
                    raise
                except Exception as exc:
                    sys.stderr.write(f'wlroots: standalone ScreenCast unavailable: {exc}; using grim\n')
                    self.stop_frame_buffer()
                    self._close_portal()
            if self.capture_backend is None:
                self._use_grim()
            self.started, self.alive, self.devices = True, True, 3
            return self.session or 'wlroots'
        except Exception:
            self.stop_frame_buffer()
            self._close_portal()
            self.client.close()
            raise

    def _close_portal(self):
        if self.session and BUS:
            try:
                BUS.call_sync(PORTAL, self.session, 'org.freedesktop.portal.Session', 'Close',
                              None, None, 0, 5000, None)
            except Exception: pass
        self.session = None

    def _start_screencast(self):
        sc = 'org.freedesktop.portal.ScreenCast'
        app_id = os.environ.get('COMPUTERCTRL_APP_ID')
        if app_id:
            self._call('org.freedesktop.host.portal.Registry', 'Register',
                       GLib.Variant('(sa{sv})', (app_id, {})))
        def success(response):
            if response.get('code') == 1:
                raise CaptureConsentDenied('ScreenCast consent was cancelled; restart screen access to try again')
            if response.get('code') != 0:
                raise RuntimeError(f'ScreenCast request failed: {response}')
            return response.get('res', {})
        res = success(self._request(sc, 'CreateSession', lambda t: GLib.Variant('(a{sv})', ({
            'session_handle_token': GLib.Variant('s', _portal_token('sess')),
            'handle_token': GLib.Variant('s', t)},))))
        self.session = res['session_handle']
        success(self._sel(sc, 'SelectSources', {'types': GLib.Variant('u', 1)}, 'wlsrc'))
        res = success(self._request(sc, 'Start', lambda t: GLib.Variant('(osa{sv})',
            (self.session, '', {'handle_token': GLib.Variant('s', t)}))))
        self.streams = list(res.get('streams') or [])
        if not self.streams: raise RuntimeError('ScreenCast returned no streams')
        self.stream = self.streams[0]
        self._parse_stream_geometry(self.stream)
        self._portal_viewport()
        Remote.start_frame_buffer(self)
        if self.frames is None or not self.frames.request_fresh(timeout=3):
            raise RuntimeError('ScreenCast stream did not produce a frame')
        self.capture_backend = 'screencast'
        def closed(*_):
            # Consent revocation blocks input too; no silent switch to grim.
            self.started = self.alive = False
            self.control.revoke('screen-permission-ended')
        BUS.signal_subscribe(PORTAL, 'org.freedesktop.portal.Session', 'Closed',
                             self.session, None, 0, closed)

    def _portal_viewport(self, stream=None):
        # xdpw can omit position. Only infer it for a single-output desktop;
        # matching resolution alone is ambiguous on identical monitors.
        if len(self.client.outputs) == 1:
            rect = output_rectangle(next(iter(self.client.outputs.values())))
        else:
            props = stream[1] if stream is not None else {}
            position = props.get('position') if stream is not None else self.stream_position
            size = (props.get('logical_size') or props.get('size')) if stream is not None else self.stream_size
            if not position or not size:
                raise RuntimeError('ScreenCast lacks unambiguous multi-output logical geometry')
            rect = (*position, *size)
            if rect not in [output_rectangle(o) for o in self.client.outputs.values()]:
                raise RuntimeError('ScreenCast geometry does not identify a logical output')
        if stream is None: self.viewport = rect
        return rect

    def _use_grim(self):
        self.capture_backend = 'grim'
        self.viewport = self.extent
        self.stream_size = self.extent[2:]
        self.stream_position = self.extent[:2]
        self.stream = None
        self.streams = []
        self.frames = GrimFrames(self.extent)
        if not self.frames.request_fresh():
            raise RuntimeError(self.frames.error)

    def start_frame_buffer(self):
        if self.frames is not None: return
        if self.capture_backend == 'grim':
            if self.frames is None: self.frames = GrimFrames(self.extent)
        else:
            Remote.start_frame_buffer(self)

    def check_capture_health(self):
        if not self.alive: return
        try:
            extent = self.client.sync_layout()
            signature = self._signature()
        except Exception:
            self.alive = self.started = False
            self.control.revoke('compositor-disconnected')
            raise
        if signature != self.layout_signature:
            self.extent = extent
            self.layout_signature = signature
            self.invalidate_capture('display-configuration-changed')
        Remote.check_capture_health(self)

    def recover_capture(self):
        if self.display_session_restart_required and self.capture_backend == 'grim':
            self.stop_frame_buffer()
            self._use_grim()
            self.display_session_restart_required = False
        return Remote.recover_capture(self)

    def shared_screens(self):
        if self.capture_backend != 'grim': return Remote.shared_screens(self)
        return {'screens': [{'index': 0, 'name': 'Full logical output layout', 'selected': True,
                             'captureSize': list(self.extent[2:]), 'position': list(self.extent[:2])}],
                'selectedIndex': 0, 'captureId': self.capture_id,
                'coordinateSpace': 'selected-screenshot-pixels', 'keyboardScope': 'active desktop window'}

    def select_screen(self, index):
        if self.capture_backend == 'grim':
            if int(index) != 0: raise ValueError('grim exposes one full-layout screenshot')
            return self.shared_screens()
        index = int(index)
        if not 0 <= index < len(self.streams):
            raise ValueError('Screen is not among the sources approved for this session')
        viewport = self._portal_viewport(self.streams[index])
        result = Remote.select_screen(self, index)
        self.viewport = viewport
        return result

    def _guard(self, releasing=False):
        if releasing: return
        # Registry changes may arrive between samples of a drag/human path or
        # between keys. Fence each new event, while still allowing releases.
        self.check_capture_health()
        if self.killed or kill_latched():
            self.killed = True
            self.control.revoke('emergency-stop')
            raise RuntimeError('ComputerCTRL emergency stop is active')
        if not self.started or not self.alive:
            raise RuntimeError('Screen access has ended; restart screen access')
        self.require_control()

    def _move_abs_raw(self, x, y):
        self._guard()
        if not all(math.isfinite(float(v)) for v in (x, y)):
            raise ValueError('Pointer coordinates must be finite')
        x, y = self.clamp_to_stream(x, y)
        coords = absolute_motion(x, y, self.stream_bounds(), self.viewport, self.extent)
        self.client.pointer.motion_absolute(timestamp(), *coords)
        self.client.pointer.frame()
        self.client.display.roundtrip()
        self.last_pos = (int(x), int(y))
        self.last_pos_at, self.last_pos_scope = time.monotonic(), self.capture_id

    def moverel(self, dx, dy):
        self._guard()
        dx, dy = float(dx), float(dy)
        if not all(math.isfinite(v) for v in (dx, dy)):
            raise ValueError('Pointer coordinates must be finite')
        known = self.last_pos_at is not None and self.last_pos_scope == self.capture_id
        pixels = self.stream_bounds()
        self.client.pointer.motion(timestamp(), dx*self.viewport[2]/pixels[0],
                                   dy*self.viewport[3]/pixels[1])
        self.client.pointer.frame()
        self.client.display.roundtrip()
        self.last_pos = (self.last_pos[0]+int(dx), self.last_pos[1]+int(dy))
        self.last_pos_at = time.monotonic() if known else None
        self.last_pos_scope = self.capture_id if known else None

    def button(self, btn, pressed):
        from wayland_input import BTN
        self._guard(releasing=not pressed)
        if btn not in BTN: raise ValueError(f'unknown button: {btn}')
        self.client.pointer.button(timestamp(), BTN[btn], int(pressed))
        self.client.pointer.frame()
        self.client.display.roundtrip()

    def keysym(self, symbol, pressed):
        self._guard(releasing=not pressed)
        self.client.key(symbol, pressed)

    def type(self, text):
        from input_style import key_delay_s, sleep_s
        symbols = [unicode_keysym(char) for char in text]  # validate before delivery
        for offset in range(0, len(symbols), 200):
            self._guard()
            self.client.upload_keymap(symbols[offset:offset+200])
            for char, symbol in zip(text[offset:offset+200], symbols[offset:offset+200], strict=True):
                self._chord([symbol], self.keysym)
                sleep_s(key_delay_s(char))
        self._keysym_ok = True

    def key(self, sequence):
        symbols = chord_symbols(sequence)
        self._guard()
        self.client.upload_keymap(symbols)
        self._chord(symbols, self.keysym)
        self._keysym_ok = True

    def scroll(self, amount):
        self._guard()
        steps = -int(amount)  # positive public amount scrolls up
        if not steps: return
        pointer = self.client.pointer
        pointer.axis_source(0)  # wheel
        # This protocol request carries both the continuous axis value and
        # discrete wheel steps in one event, followed by frame.
        pointer.axis_discrete(timestamp(), 0, steps * 10.0, steps)
        pointer.frame()
        self.client.display.roundtrip()

    def close(self):
        self.stop_frame_buffer()
        self._close_portal()
        self.client.close()
