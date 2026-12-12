#!/usr/bin/env python3
"""Live frame buffer from a portal RemoteDesktop / ScreenCast PipeWire node.

Attaches GStreamer pipewiresrc to the stream node opened at authorize time and
keeps the latest RGB frame (+ age). Used so agents can observe without a full
portal Screenshot round-trip every tick (critical for games / ads / motion).

API is process-local; the Wayland daemon owns one instance and serves frames
over the control socket (frame / frame_meta / screenshot-from-stream).
"""
from __future__ import annotations

import json
import os
import struct
import threading
import time
from typing import Any


def _hud_geom() -> dict[str, Any] | None:
    """Read overlay geometry published by hud_overlay.py (if any)."""
    candidates = []
    xdg_rt = os.environ.get('XDG_RUNTIME_DIR')
    if xdg_rt:
        candidates.append(os.path.join(xdg_rt, 'computerctrl', 'hud.json'))
    candidates.append(os.path.join(
        os.environ.get('XDG_STATE_HOME') or os.path.join(os.path.expanduser('~'), '.local', 'state'),
        'computerctrl', 'hud.json',
    ))
    for p in candidates:
        try:
            with open(p) as f:
                d = json.load(f)
            if all(k in d for k in ('x', 'y', 'w', 'h')):
                return d
        except Exception:
            continue
    return None


def _mask_hud_region(rgb: bytes, width: int, height: int) -> tuple[bytes, bool]:
    """Black out the HUD rectangle so agents do not see the stop banner.

    Compositors rarely offer true capture-exclusion; this is the reliable path
    for our own stream frames. Portal screenshots still may include the HUD
    (host-exclude still drops its a11y/OCR marks).
    """
    geom = _hud_geom()
    if not geom:
        return rgb, False
    try:
        x, y, w, h = int(geom['x']), int(geom['y']), int(geom['w']), int(geom['h'])
    except Exception:
        return rgb, False
    # Pad slightly so motion animation does not leak banner pixels.
    pad = 6
    x0 = max(0, x - pad)
    y0 = max(0, y - pad)
    x1 = min(width, x + w + pad)
    y1 = min(height, y + h + pad)
    if x1 <= x0 or y1 <= y0:
        return rgb, False
    buf = bytearray(rgb)
    row = width * 3
    # Fill with near-black (not pure 0 — easier to spot in debug if needed)
    fill = bytes((18, 18, 22))
    replacement = fill * (x1 - x0)
    for yy in range(y0, y1):
        off = yy * row + x0 * 3
        buf[off:off + len(replacement)] = replacement
    return bytes(buf), True


def _png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Minimal PNG encoder (RGB8) — avoids tying the hot path to ImageMagick."""
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + tag + data + struct.pack(
            '>I', zlib.crc32(tag + data) & 0xFFFFFFFF
        )

    raw = b''.join(b'\x00' + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
        + chunk(b'IDAT', zlib.compress(raw, 3))
        + chunk(b'IEND', b'')
    )


class StreamFrameBuffer:
    """Background PipeWire consumer; thread-safe latest-frame store."""

    def __init__(self):
        self._lock = threading.Lock()
        self._fresh = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._checked_ts = 0.0
        self._idle = False
        self._active_until = time.monotonic() + 2.0
        self._required_after = 0.0
        try:
            self._idle_seconds = max(0.0, float(os.environ.get('COMPUTERCTRL_CAPTURE_IDLE_S', '2')))
        except ValueError:
            self._idle_seconds = 2.0
        self._rgb: bytes | None = None
        self._w = 0
        self._h = 0
        self._ts = 0.0          # monotonic seconds of last frame
        self._frames = 0
        self._error: str | None = None
        self._node_id: int | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._pipeline = None
        self._appsink = None

    # ---- public ------------------------------------------------------------
    def start(self, node_id: int, fd: int | None = None) -> None:
        """Begin consuming frames. `fd` is portal OpenPipeWireRemote (optional)."""
        self.stop()
        with self._lock:
            self._rgb = None
            self._w = self._h = self._frames = 0
            self._ts = 0.0
            self._checked_ts = 0.0
        self._node_id = int(node_id)
        self._error = None
        self._running = True
        self._thread = threading.Thread(
            target=self._run_owned,
            args=(int(node_id), fd),
            name='computerctrl-stream-frame',
            daemon=True,
        )
        self._thread.start()

    def _run_owned(self, node_id, fd):
        try:
            self._run(node_id, fd)
        except Exception as exc:
            with self._lock:
                self._error = f'capture failed: {exc}'
        finally:
            self._running = False
            with self._fresh:
                self._fresh.notify_all()
            if fd is not None and fd >= 0:
                os.close(fd)

    def stop(self) -> None:
        self._running = False
        self._wake.set()
        with self._fresh:
            self._fresh.notify_all()
        pipe = self._pipeline
        if pipe is not None:
            try:
                from gi.repository import Gst
                pipe.set_state(Gst.State.NULL)
            except Exception:
                pass
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None
        self._pipeline = None
        self._appsink = None

    def touch(self, *, after_input=False):
        """Keep capture processing awake while useful; passive status never wakes it."""
        with self._lock:
            now = time.monotonic()
            self._active_until = now + self._idle_seconds
            if after_input:
                self._required_after = now
            self._idle = False
        self._wake.set()

    def request_fresh(self, timeout=1.5):
        self.touch()
        with self._fresh:
            deadline = time.monotonic() + timeout
            while self._running:
                if self._rgb is not None and self._checked_ts >= self._required_after and time.monotonic() - self._checked_ts <= .2:
                    return True
                if self._error:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._fresh.wait(remaining)
        return False

    def meta(self) -> dict[str, Any]:
        with self._lock:
            age_ms = None
            if self._ts > 0:
                age_ms = int(max(0.0, (time.monotonic() - (self._checked_ts or self._ts)) * 1000))
            return {
                'source': 'pipewire' if self._node_id is not None else None,
                'nodeId': self._node_id,
                'running': self._running and self._thread is not None and self._thread.is_alive(),
                'width': self._w,
                'height': self._h,
                'frames': self._frames,
                'ageMs': age_ms,
                'contentAgeMs': int((time.monotonic() - self._ts) * 1000) if self._ts else None,
                'hasFrame': self._rgb is not None and self._w > 0,
                'error': self._error,
                'captureMode': 'idle' if self._idle else 'active',
            }

    def age_ms(self) -> int | None:
        return self.meta().get('ageMs')

    def save_png(
        self,
        path: str,
        *,
        mask_hud: bool = True,
        center=None,
        crop_size=None,
        image_format: str = 'png',
        max_width: int | None = None,
    ) -> dict[str, Any]:
        """Write latest frame to path. Returns meta + ok flag.

        When mask_hud is true (default), paints out the ComputerCtrl HUD rect
        published in hud.json so the agent does not OCR/see the kill banner.
        Supports optional JPEG encoding and max_width downscaling to cut payload
        size and token cost while preserving screenSize / coordinateScale.
        """
        if self._running and not self.request_fresh():
            return {'ok': False, 'error': 'fresh_frame_timeout', 'frame': self.meta()}
        with self._lock:
            rgb, w, h, ts = self._rgb, self._w, self._h, self._checked_ts or self._ts
            content_ts = self._ts
        if not rgb or w <= 0 or h <= 0:
            return {'ok': False, 'error': 'no_frame', **self.meta()}
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            out_rgb = rgb
            masked = False
            if mask_hud and os.environ.get('COMPUTERCTRL_MASK_HUD', '1').strip() not in (
                '0', 'false', 'no', 'off',
            ):
                out_rgb, masked = _mask_hud_region(rgb, w, h)
            from PIL import Image
            import io
            picture = Image.frombytes('RGB', (w, h), out_rgb)
            region = None
            if center is not None:
                x, y = map(int, center)
                cw, ch = map(int, crop_size)
                if not (0 <= x < w and 0 <= y < h):
                    raise ValueError('Anchor must be inside the selected screenshot')
                if not (64 <= cw <= 1024 and 64 <= ch <= 1024):
                    raise ValueError('Region dimensions must be 64–1024 pixels')
                left, top = max(0,x-cw//2), max(0,y-ch//2)
                right, bottom = min(w,x+(cw+1)//2), min(h,y+(ch+1)//2)
                region = [left,top,right-left,bottom-top]
                picture = picture.crop((left,top,right,bottom))
            coord_scale = 1.0
            if max_width is not None:
                mw = int(max_width)
                if not (320 <= mw <= 4096):
                    raise ValueError('max_width must be between 320 and 4096')
                if picture.width > mw:
                    ratio = mw / float(picture.width)
                    new_h = max(1, int(round(picture.height * ratio)))
                    coord_scale = round(picture.width / float(mw), 6)
                    picture = picture.resize((mw, new_h), Image.Resampling.BILINEAR)
            fmt_norm = (image_format or 'png').strip().lower()
            if fmt_norm in ('jpg', 'jpeg'):
                pil_fmt = 'JPEG'
                mime = 'image/jpeg'
                save_kwargs = {'quality': 82, 'optimize': False}
            elif fmt_norm == 'png':
                pil_fmt = 'PNG'
                mime = 'image/png'
                save_kwargs = {'compress_level': 1}
            else:
                raise ValueError('Unsupported frame format (expected png or jpeg)')
            encoded = io.BytesIO()
            picture.save(encoded, format=pil_fmt, **save_kwargs)
            data = encoded.getvalue()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, 'wb', closefd=False) as output:
                    output.write(data)
            finally:
                os.close(fd)
            age_ms = int(max(0.0, (time.monotonic() - ts) * 1000)) if ts else None
            return {
                'ok': True,
                'path': path,
                'width': picture.width,
                'height': picture.height,
                'screenSize': [w,h],
                'coordinateScale': coord_scale,
                'mimeType': mime,
                'region': region,
                'ageMs': age_ms,
                'contentAgeMs': int((time.monotonic()-content_ts)*1000) if content_ts else None,
                'bytes': len(data),
                'source': 'pipewire',
                'nodeId': self._node_id,
                'hudMasked': masked,
            }
        except Exception as e:
            return {'ok': False, 'error': str(e), **self.meta()}

    # ---- gstreamer thread --------------------------------------------------
    def _run(self, node_id: int, fd: int | None) -> None:
        import gi
        gi.require_version('Gst', '1.0')
        gi.require_version('GstVideo', '1.0')
        from gi.repository import Gst, GstVideo
        from PIL import Image
        Gst.init(None)
        try:
            fps = max(1, min(120, int(os.environ.get('COMPUTERCTRL_CAPTURE_FPS', '15'))))
        except ValueError:
            fps = 15
        # Keep the newest native sample in a bounded C queue. Idle time performs
        # no Python pixel mapping, RGB conversion or copies. Unlike a valve,
        # this retains screen changes which occur while the consumer is idle.
        source = f'pipewiresrc name=producer path={node_id} do-timestamp=true'
        if fd is not None and fd >= 0:
            source += f' fd={fd}'
        desc = (source + f' ! video/x-raw,max-framerate={fps}/1,format=(string){{BGRx,RGBx,BGRA,RGBA,RGB,BGR}}'
                + ' ! appsink name=sink emit-signals=false max-buffers=1 drop=true sync=false')
        pipeline = Gst.parse_launch(desc)
        sink = pipeline.get_by_name('sink')
        self._pipeline, self._appsink = pipeline, sink
        # Report a disappeared producer as an error, never as a still-live image.
        producer = pipeline.get_by_name('producer')
        if producer.find_property('on-disconnect'):
            producer.set_property('on-disconnect', 2)
        bus = pipeline.get_bus()
        next_pull = 0.0
        self.touch()
        try:
            if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError('Could not start PipeWire capture')
            while self._running:
                msg = bus.timed_pop_filtered(10 * Gst.MSECOND,
                                             Gst.MessageType.ERROR | Gst.MessageType.EOS)
                if msg:
                    raise RuntimeError(msg.parse_error()[0].message
                                       if msg.type == Gst.MessageType.ERROR else 'Capture ended')
                now = time.monotonic()
                with self._lock:
                    self._idle = self._idle_seconds > 0 and now >= self._active_until
                    idle = self._idle
                if idle:
                    self._wake.wait(.1)
                    self._wake.clear()
                    continue
                if now < next_pull:
                    continue
                next_pull = now + 1.0 / fps
                checked_at = time.monotonic()
                sample = sink.emit('try-pull-sample', 0)
                if sample is not None:
                    caps = sample.get_caps()
                    info = GstVideo.VideoInfo.new_from_caps(caps)
                    fmt = caps.get_structure(0).get_value('format')
                    raw_mode = {'BGRx':'BGRX','BGRA':'BGRX','RGBx':'RGBX',
                                'RGBA':'RGBX','RGB':'RGB','BGR':'BGR'}[fmt]
                    buffer = sample.get_buffer()
                    ok, mapped = buffer.map(Gst.MapFlags.READ)
                    if not ok:
                        raise RuntimeError('Could not map the captured frame')
                    try:
                        view = memoryview(mapped.data)[info.offset[0]:]
                        image = Image.frombytes('RGB', (info.width, info.height),
                                                view, 'raw', raw_mode, info.stride[0], 1)
                        data = image.tobytes()
                    finally:
                        buffer.unmap(mapped)
                    # Drop the GstSample reference promptly so the producer's
                    # small buffer pool cannot be held hostage by Python.
                    sample = buffer = None
                    with self._lock:
                        self._rgb, self._w, self._h = data, info.width, info.height
                        self._ts = checked_at
                        self._frames += 1
                        self._error = None
                with self._fresh:
                    # No queued sample on a healthy stream means the screen is
                    # unchanged. Preserve content age separately from this poll.
                    self._checked_ts = checked_at
                    self._fresh.notify_all()
        finally:
            pipeline.set_state(Gst.State.NULL)
            self._running = False


def open_portal_pipewire_fd(bus, session_handle: str) -> int | None:
    """Call RemoteDesktop.OpenPipeWireRemote; return a dup'd FD or None."""
    from gi.repository import Gio, GLib

    try:
        # (oa{sv}) → (h) with Unix FD list
        res, fd_list = bus.call_with_unix_fd_list_sync(
            'org.freedesktop.portal.Desktop',
            '/org/freedesktop/portal/desktop',
            'org.freedesktop.portal.RemoteDesktop',
            'OpenPipeWireRemote',
            GLib.Variant('(oa{sv})', (session_handle, {})),
            GLib.VariantType('(h)'),
            Gio.DBusCallFlags.NONE,
            -1,
            None,  # fd list in
            None,  # cancellable
        )
        idx = res.unpack()[0]
        # UnixFDList.get already returns a duplicate owned by the caller.
        return fd_list.get(idx)
    except Exception:
        # Fallback: ScreenCast interface (some portal builds only expose it there)
        try:
            res, fd_list = bus.call_with_unix_fd_list_sync(
                'org.freedesktop.portal.Desktop',
                '/org/freedesktop/portal/desktop',
                'org.freedesktop.portal.ScreenCast',
                'OpenPipeWireRemote',
                GLib.Variant('(oa{sv})', (session_handle, {})),
                GLib.VariantType('(h)'),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
                None,
            )
            idx = res.unpack()[0]
            return fd_list.get(idx)
        except Exception:
            return None
