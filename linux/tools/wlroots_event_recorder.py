#!/usr/bin/env python3
"""Fullscreen native Wayland test surface; records received events as JSONL."""
import json
import ctypes
import ctypes.util
import mmap
import os
import sys
from pathlib import Path

from pywayland.client import Display
from computerctrl_protocols.wayland import WlCompositor, WlShm, WlSeat
from computerctrl_protocols.xdg_shell import XdgWmBase


class KeyboardState:
    """Small test-only libxkbcommon reader; no additional Python dependencies."""
    def __init__(self):
        self.lib = ctypes.CDLL(ctypes.util.find_library('xkbcommon') or 'libxkbcommon.so.0')
        ptr, uint = ctypes.c_void_p, ctypes.c_uint
        signatures = {
            'xkb_context_new': (ptr, [uint]),
            'xkb_keymap_new_from_string': (ptr, [ptr, ctypes.c_char_p, uint, uint]),
            'xkb_state_new': (ptr, [ptr]), 'xkb_state_key_get_one_sym': (uint, [ptr, uint]),
            'xkb_state_key_get_utf8': (ctypes.c_int, [ptr, uint, ctypes.c_char_p, ctypes.c_size_t]),
            'xkb_state_update_mask': (uint, [ptr, uint, uint, uint, uint, uint, uint]),
            'xkb_state_unref': (None, [ptr]), 'xkb_keymap_unref': (None, [ptr]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(self.lib, name)
            function.restype, function.argtypes = result, args
        self.context = self.lib.xkb_context_new(0)
        self.keymap = self.state = None

    def replace(self, text):
        if self.state: self.lib.xkb_state_unref(self.state)
        if self.keymap: self.lib.xkb_keymap_unref(self.keymap)
        self.keymap = self.lib.xkb_keymap_new_from_string(self.context, text, 1, 0)
        if not self.keymap: raise RuntimeError('Received keymap did not compile')
        self.state = self.lib.xkb_state_new(self.keymap)

    # wlroots may send enter/modifiers/keys before an XKB_V1 keymap arrives;
    # never hand libxkbcommon a NULL state.
    def symbol(self, code):
        return self.lib.xkb_state_key_get_one_sym(self.state, code+8) if self.state else 0
    def text(self, code):
        if not self.state: return ''
        buffer = ctypes.create_string_buffer(64)
        self.lib.xkb_state_key_get_utf8(self.state, code+8, buffer, len(buffer))
        return buffer.value.decode()
    def modifiers(self, depressed, latched, locked, group):
        if self.state: self.lib.xkb_state_update_mask(self.state, depressed, latched, locked, 0, 0, group)


def main():
    logfile, readyfile = sys.argv[1:3]
    display = Display()
    display.connect()
    registry = display.get_registry()
    proxies, input_proxies, buffers = {}, {}, []
    kbd = KeyboardState()
    state = {'width': 800, 'height': 600}
    log = open(logfile, 'w', buffering=1)
    def record(kind, **values):
        log.write(json.dumps({'kind': kind, **values}, ensure_ascii=False) + '\n')
    def capabilities(seat, caps):
        if caps & 1 and 'pointer' not in input_proxies:
            pointer = input_proxies['pointer'] = seat.get_pointer()
            pointer.dispatcher['enter'] = lambda _, serial, surface, x, y: record('enter', x=x, y=y)
            pointer.dispatcher['motion'] = lambda _, time, x, y: record('motion', x=x, y=y)
            pointer.dispatcher['button'] = lambda _, serial, time, button, pressed: record('button', button=button, pressed=pressed)
            pointer.dispatcher['axis'] = lambda _, time, axis, value: record('axis', axis=axis, value=value)
        if caps & 2 and 'keyboard' not in input_proxies:
            keyboard = input_proxies['keyboard'] = seat.get_keyboard()
            def keymap(_, format, fd, size):
                try:
                    # wlroots sends NO_KEYMAP while the seat has no keyboard yet.
                    if format == 0: return
                    if format != 1: raise RuntimeError('Expected XKB_V1 keymap')
                    with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as data:
                        kbd.replace(data[:].rstrip(b'\0'))
                finally: os.close(fd)
                record('keymap')
            def key(_, serial, time, code, pressed):
                record('key', code=code, pressed=pressed,
                       symbol=kbd.symbol(code), text=kbd.text(code))
            def modifiers(_, serial, depressed, latched, locked, group):
                kbd.modifiers(depressed, latched, locked, group)
                record('modifiers', depressed=depressed, latched=latched, locked=locked)
            keyboard.dispatcher['keymap'] = keymap
            keyboard.dispatcher['key'] = key
            keyboard.dispatcher['modifiers'] = modifiers
    interfaces = {i.name: i for i in (WlCompositor, WlShm, WlSeat, XdgWmBase)}
    def added(registry, name, interface, version):
        cls = interfaces.get(interface)
        if cls is None: return
        proxy = proxies[interface] = registry.bind(name, cls, min(version, cls.version))
        if interface == WlSeat.name: proxy.dispatcher['capabilities'] = capabilities
        if interface == XdgWmBase.name: proxy.dispatcher['ping'] = lambda wm, serial: wm.pong(serial)
    registry.dispatcher['global'] = added
    display.roundtrip()
    surface = proxies[WlCompositor.name].create_surface()
    xdg_surface = proxies[XdgWmBase.name].get_xdg_surface(surface)
    toplevel = xdg_surface.get_toplevel()
    toplevel.set_app_id('computerctrl-wlroots-test')
    toplevel.set_title('ComputerCTRL isolated event receiver')
    toplevel.set_fullscreen(None)
    def configured(_, width, height, states):
        if width and height: state.update(width=width, height=height)
    toplevel.dispatcher['configure'] = configured
    def surface_configured(_, serial):
        xdg_surface.ack_configure(serial)
        width, height = state['width'], state['height']
        size = width * height * 4
        fd = os.memfd_create('computerctrl-test-surface', os.MFD_CLOEXEC)
        try:
            os.ftruncate(fd, size)
            with mmap.mmap(fd, size) as data: data[:] = b'\x44\x33\x22\xff' * (width*height)
            pool = proxies[WlShm.name].create_pool(fd, size)
            buffer = pool.create_buffer(0, width, height, width*4, 0)
            buffers.append(buffer)
            pool.destroy()
        finally: os.close(fd)
        surface.attach(buffer, 0, 0)
        surface.damage(0, 0, width, height)
        surface.commit()
        display.flush()
        Path(readyfile).touch()
        record('configure', width=width, height=height)
    xdg_surface.dispatcher['configure'] = surface_configured
    surface.commit()
    display.flush()
    try:
        while True: display.dispatch(block=True)
    finally:
        log.close()
        display.disconnect()


if __name__ == '__main__': main()
