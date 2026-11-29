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
    for yy in range(y0, y1):
        off = yy * row + x0 * 3
        for xx in range(x0, x1):
            i = yy * row + xx * 3
            buf[i:i + 3] = fill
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
        self._loop = None

    # ---- public ------------------------------------------------------------
    def start(self, node_id: int, fd: int | None = None) -> None:
        """Begin consuming frames. `fd` is portal OpenPipeWireRemote (optional)."""
        self.stop()
        self._node_id = int(node_id)
        self._error = None
        self._running = True
        self._thread = threading.Thread(
            target=self._run,
            args=(int(node_id), fd),
            name='computerctrl-stream-frame',
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        pipe = self._pipeline
        loop = self._loop
        if loop is not None:
            try:
                loop.quit()
            except Exception:
                pass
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
        self._loop = None

    def meta(self) -> dict[str, Any]:
        with self._lock:
            age_ms = None
            if self._ts > 0:
                age_ms = int(max(0.0, (time.monotonic() - self._ts) * 1000))
            return {
                'source': 'pipewire' if self._node_id is not None else None,
                'nodeId': self._node_id,
                'running': self._running and self._thread is not None and self._thread.is_alive(),
                'width': self._w,
                'height': self._h,
                'frames': self._frames,
                'ageMs': age_ms,
                'hasFrame': self._rgb is not None and self._w > 0,
                'error': self._error,
            }

    def age_ms(self) -> int | None:
        return self.meta().get('ageMs')

    def save_png(self, path: str, *, mask_hud: bool = True) -> dict[str, Any]:
        """Write latest frame to path. Returns meta + ok flag.

        When mask_hud is true (default), paints out the ComputerCTRL HUD rect
        published in hud.json so the agent does not OCR/see the kill banner.
        """
        with self._lock:
            rgb, w, h, ts = self._rgb, self._w, self._h, self._ts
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
            data = _png_rgb(w, h, out_rgb)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            age_ms = int(max(0.0, (time.monotonic() - ts) * 1000)) if ts else None
            return {
                'ok': True,
                'path': path,
                'width': w,
                'height': h,
                'ageMs': age_ms,
                'bytes': len(data),
                'source': 'pipewire',
                'nodeId': self._node_id,
                'hudMasked': masked,
            }
        except Exception as e:
            return {'ok': False, 'error': str(e), **self.meta()}

    # ---- gstreamer thread --------------------------------------------------
    def _run(self, node_id: int, fd: int | None) -> None:
        try:
            import gi
            gi.require_version('Gst', '1.0')
            from gi.repository import Gst, GLib
            Gst.init(None)
        except Exception as e:
            with self._lock:
                self._error = f'gstreamer unavailable: {e}'
            return

        # path = node id from portal streams[]; fd = portal PW remote when available.
        # do-timestamp helps age tracking; max-buffers keeps latency low.
        parts = [
            'pipewiresrc',
            f'path={node_id}',
            'do-timestamp=true',
            'keepalive-time=1000',
            'resend-last=true',
        ]
        if fd is not None and fd >= 0:
            parts.append(f'fd={fd}')
        # Convert to tightly packed RGB for cheap PNG encode.
        desc = (
            ' '.join(parts)
            + ' ! videoconvert ! video/x-raw,format=RGB'
            + ' ! appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false'
        )
        try:
            pipeline = Gst.parse_launch(desc)
        except Exception as e:
            with self._lock:
                self._error = f'pipeline parse failed: {e}'
            return

        sink = pipeline.get_by_name('sink')
        if sink is None:
            with self._lock:
                self._error = 'appsink missing'
            return

        self._pipeline = pipeline
        self._appsink = sink
        loop = GLib.MainLoop()
        self._loop = loop

        def on_sample(appsink):
            sample = appsink.emit('pull-sample')
            if sample is None:
                return Gst.FlowReturn.OK
            try:
                buf = sample.get_buffer()
                caps = sample.get_caps().get_structure(0)
                w = int(caps.get_value('width'))
                h = int(caps.get_value('height'))
                ok, mapinfo = buf.map(Gst.MapFlags.READ)
                if not ok:
                    return Gst.FlowReturn.OK
                try:
                    data = bytes(mapinfo.data)
                finally:
                    buf.unmap(mapinfo)
                # Expect tightly packed RGB (stride = w*3). If padded, skip.
                expect = w * h * 3
                if len(data) < expect:
                    return Gst.FlowReturn.OK
                if len(data) > expect:
                    # Possible row padding — try to de-pad if stride is multiple of 4.
                    stride = len(data) // h if h else 0
                    if stride >= w * 3 and stride * h == len(data):
                        rows = []
                        row_bytes = w * 3
                        for y in range(h):
                            off = y * stride
                            rows.append(data[off:off + row_bytes])
                        data = b''.join(rows)
                    else:
                        data = data[:expect]
                with self._lock:
                    self._rgb = data
                    self._w = w
                    self._h = h
                    self._ts = time.monotonic()
                    self._frames += 1
                    self._error = None
            except Exception as e:
                with self._lock:
                    self._error = f'frame map: {e}'
            return Gst.FlowReturn.OK

        sink.connect('new-sample', on_sample)

        bus = pipeline.get_bus()
        bus.add_signal_watch()

        def on_bus(_bus, msg):
            t = msg.type
            if t == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                with self._lock:
                    self._error = f'gst error: {err.message}'
                loop.quit()
            elif t == Gst.MessageType.EOS:
                with self._lock:
                    self._error = self._error or 'gst eos'
                loop.quit()
            return True

        bus.connect('message', on_bus)
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            with self._lock:
                self._error = 'failed to start pipewiresrc (node gone or no permission)'
            return

        try:
            while self._running:
                loop.run()
                break
        finally:
            try:
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            with self._lock:
                if self._running and not self._error and self._frames == 0:
                    self._error = 'no frames received'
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
        fd = fd_list.get(idx)
        # Dup so GStreamer owns a stable fd even if list is freed.
        return os.dup(fd)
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
            return os.dup(fd_list.get(idx))
        except Exception:
            return None
