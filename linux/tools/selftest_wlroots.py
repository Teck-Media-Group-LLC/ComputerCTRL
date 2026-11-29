#!/usr/bin/env python3
"""Offline wlroots tests. No Wayland connection or session bus is opened."""
import ctypes
import ctypes.util
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wlroots_protocol import (MODIFIERS, REQUIRED_GLOBALS, absolute_motion,
                              chord_symbols, generate_keymap, layout_extent,
                              output_rectangle, select_backend, unicode_keysym,
                              unsupported_portal_error)


class Keymaps(unittest.TestCase):
    def test_ascii_unicode_and_controls(self):
        text = 'aAZ !éλ世🙂\n\t'
        symbols = [unicode_keysym(ch) for ch in text]
        keymap, codes = generate_keymap(symbols)
        self.assertTrue(keymap.endswith('\0'))
        self.assertEqual(codes.keys(), set(symbols) | MODIFIERS.keys())
        self.assertEqual(len(codes.values()), len(set(codes.values())))
        self.assertEqual(unicode_keysym('é'), 0xe9)
        self.assertEqual(unicode_keysym('🙂'), 0x101f642)
        self.assertEqual(unicode_keysym('\n'), 0xff0d)
        self.assertIn('type="ONE_LEVEL"', keymap)
        for ch in ('\0', '\ud800'):
            with self.assertRaises(ValueError): unicode_keysym(ch)

    def test_chords(self):
        self.assertEqual(chord_symbols('ctrl+alt+super+shift+Left'),
                         [0xffe3, 0xffe9, 0xffeb, 0xffe1, 0xff51])
        self.assertEqual(chord_symbols('Control+Return'), [0xffe3, 0xff0d])
        self.assertEqual(chord_symbols('F12'), [0xffc9])
        for sequence in ('ctrl+bogus', 'ctrl++', ''):
            with self.assertRaises(ValueError): chord_symbols(sequence)
        keymap, codes = generate_keymap(chord_symbols('ctrl+shift+a'))
        self.assertIn('modifier_map Control', keymap)
        self.assertIn('modifier_map Shift', keymap)
        self.assertIn(ord('a'), codes)

    def test_capacity(self):
        with self.assertRaises(ValueError): generate_keymap(range(300))
        symbols = [unicode_keysym(chr(0x400+i)) for i in range(1000)]
        for offset in range(0, len(symbols), 200):
            _, codes = generate_keymap(symbols[offset:offset+200])
            self.assertLessEqual(max(codes.values()), 247)

    def test_libxkbcommon_compiles_and_preserves_symbols(self):
        try:
            lib = ctypes.CDLL(ctypes.util.find_library('xkbcommon') or 'libxkbcommon.so.0')
        except OSError:
            self.skipTest('libxkbcommon not available (run in wlroots-test shell)')
        def bind(name, result, args):
            function = getattr(lib, name)
            function.restype, function.argtypes = result, args
            return function
        ptr, uint = ctypes.c_void_p, ctypes.c_uint
        context_new = bind('xkb_context_new', ptr, [uint])
        compile_map = bind('xkb_keymap_new_from_string', ptr, [ptr, ctypes.c_char_p, uint, uint])
        state_new = bind('xkb_state_new', ptr, [ptr])
        symbol_at = bind('xkb_state_key_get_one_sym', uint, [ptr, uint])
        update = bind('xkb_state_update_mask', uint, [ptr, uint, uint, uint, uint, uint, uint])
        symbols = [unicode_keysym(ch) for ch in 'aAéλ世🙂'] + chord_symbols('ctrl+shift+Left')
        keymap, codes = generate_keymap(symbols)
        context = context_new(0)
        keymap_ptr = state = None
        try:
            keymap_ptr = compile_map(context, keymap.encode('ascii'), 1, 0)
            self.assertTrue(keymap_ptr, 'generated keymap must compile')
            state = state_new(keymap_ptr)
            for symbol in symbols:
                self.assertEqual(symbol_at(state, codes[symbol]+8), symbol)
            update(state, 1 | 4 | 8 | 64, 0, 0, 0, 0, 0)
            for symbol in symbols:
                self.assertEqual(symbol_at(state, codes[symbol]+8), symbol)
        finally:
            for name, value in [('xkb_state_unref', state), ('xkb_keymap_unref', keymap_ptr),
                                ('xkb_context_unref', context)]:
                if value: bind(name, None, [ptr])(value)


class Coordinates(unittest.TestCase):
    def test_negative_origin_and_fractional_scaling(self):
        outputs = [{'logical_position': (-1280, 200), 'logical_size': (1280, 720)},
                   {'logical_position': (0, 0), 'logical_size': (1536, 864)}]
        extent = layout_extent(outputs)
        self.assertEqual(extent, (-1280, 0, 2816, 920))
        # Selected 1920px-wide output at scale 1.25, in the full layout.
        self.assertEqual(absolute_motion(960, 540, (1920, 1080), (0, 0, 1536, 864), extent),
                         (2048*1024, 432*1024, 2816*1024, 920*1024))
        # grim -s 1 full layout: origin and pixels map without scaling.
        self.assertEqual(absolute_motion(0, 0, (2816, 920), extent, extent)[:2], (0, 0))

    def test_rotated_integer_scale_fallback(self):
        self.assertEqual(output_rectangle({'mode': (1920, 1080), 'scale': 2,
                                          'transform': 1, 'position': (900, -50)}),
                         (900, -50, 540, 960))

    def test_invalid_geometry_and_coordinates(self):
        with self.assertRaises(RuntimeError): layout_extent([])
        with self.assertRaises(RuntimeError): layout_extent([{'mode': (0, 10)}])
        for x, y in [(-1, 0), (800, 0), (0, 600), (float('nan'), 0), (float('inf'), 0)]:
            with self.assertRaises(ValueError):
                absolute_motion(x, y, (800, 600), (0, 0, 800, 600), (0, 0, 800, 600))


class Selection(unittest.TestCase):
    def test_portal_primary_and_overrides(self):
        self.assertEqual(select_backend('auto', True, REQUIRED_GLOBALS), 'portal')
        self.assertEqual(select_backend('auto', False, REQUIRED_GLOBALS), 'wlroots')
        self.assertEqual(select_backend('portal', False, ()), 'portal')
        self.assertEqual(select_backend('wlroots', True, REQUIRED_GLOBALS), 'wlroots')
        for mode in ('auto', 'wlroots'):
            with self.assertRaises(RuntimeError): select_backend(mode, False, {'zwlr_virtual_pointer_manager_v1'})
        with self.assertRaises(ValueError): select_backend('typo', True, ())

    def test_no_fallback_on_denial_timeout_or_generic_failure(self):
        for message in ('NotSupported', 'UnknownInterface', 'UnknownMethod', 'Not supported'):
            self.assertTrue(unsupported_portal_error(message))
        for message in ('response=1', 'response=2', 'permission denied', 'timeout', 'disconnected'):
            self.assertFalse(unsupported_portal_error(message))

    def test_live_selection_factories_offline(self):
        # Import with bus_get_sync intercepted, even on hosts with a live bus.
        try:
            from gi.repository import Gio
        except ImportError:
            self.skipTest('PyGObject not available')
        with patch.object(Gio, 'bus_get_sync', return_value=None):
            import wayland_input as wi
        calls = []
        class Client:
            globals = REQUIRED_GLOBALS
            def close(self): calls.append('close')
        class Wlroots:
            def __init__(self, client): pass
            def start(self): calls.append('wlroots')
        class Portal:
            def start(self): calls.append('portal')
        factories = {'portal_probe': lambda: True, 'portal_factory': Portal,
                     'client_factory': Client, 'wlroots_factory': Wlroots}
        wi.start_remote('auto', **factories)
        self.assertEqual(calls, ['portal'])
        calls.clear()
        wi.start_remote('wlroots', **factories)
        self.assertEqual(calls, ['wlroots'])
        class Unsupported:
            def start(self): raise wi.PortalUnavailable('NotSupported')
        factories['portal_factory'] = Unsupported
        calls.clear()
        wi.start_remote('auto', **factories)
        self.assertEqual(calls, ['wlroots'])
        calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'guarded daemon'):
            wi.start_remote('wlroots', allow_wlroots=False, **factories)
        self.assertEqual(calls, [])
        with self.assertRaises(wi.PortalUnavailable): wi.start_remote('portal', **factories)
        class Denied:
            def start(self): raise RuntimeError('consent denied')
        factories['portal_factory'] = Denied
        calls.clear()
        with self.assertRaises(RuntimeError): wi.start_remote('auto', **factories)
        self.assertEqual(calls, [])
        factories['portal_probe'] = lambda: False
        calls.clear()
        wi.start_remote('auto', **factories)
        self.assertEqual(calls, ['wlroots'])


class WireContracts(unittest.TestCase):
    def setUp(self):
        try:
            from gi.repository import Gio
        except ImportError:
            self.skipTest('PyGObject not available')
        with patch.object(Gio, 'bus_get_sync', return_value=None):
            import wlroots_input as wli
        self.wli = wli
        self.client = wli.WaylandClient.__new__(wli.WaylandClient)
        self.client.display = Mock()
        self.client.keyboard = Mock()
        self.client.pointer = Mock()
        self.client.held = set()
        self.client.outputs = {1: {'logical_position': (-320, 0), 'logical_size': (320, 240)},
                               2: {'logical_position': (0, 0), 'logical_size': (800, 600)}}
        self.client.sync_layout = lambda: layout_extent(self.client.outputs.values())
        self.remote = wli.WlrootsRemote(self.client)
        self.remote.started = self.remote.alive = True
        self.remote.devices = 3
        self.remote.extent = self.remote.viewport = (-320, 0, 1120, 600)
        self.remote.stream_size = (1120, 600)
        self.remote.layout_signature = self.remote._signature()
        self.claim = self.remote.control.claim('offline')
        self.remote.control_context = {'session': 'offline', 'lease': self.claim['leaseToken']}
        self.latch = patch.object(wli, 'kill_latched', return_value=None)
        self.latch.start()
        self.addCleanup(self.latch.stop)

    def test_absolute_motion_button_and_scroll_wire(self):
        self.remote._move_abs_raw(440, 150)
        args = self.client.pointer.motion_absolute.call_args.args
        self.assertEqual(args[1:], (440*1024, 150*1024, 1120*1024, 600*1024))
        self.remote.button('right', True)
        self.assertEqual(self.client.pointer.button.call_args.args[1:], (0x111, 1))
        self.remote.scroll(2)
        self.client.pointer.axis_source.assert_called_with(0)
        self.assertEqual(self.client.pointer.axis_discrete.call_args.args[1:], (0, -20.0, -2))
        self.assertEqual(self.client.pointer.frame.call_count, 3)

    def test_invalid_motion_is_not_sent_and_relative_estimate_tracks(self):
        for move in (self.remote._move_abs_raw, self.remote.moverel):
            with self.assertRaises(ValueError): move(float('nan'), 0)
        self.client.pointer.motion_absolute.assert_not_called()
        self.client.pointer.motion.assert_not_called()
        self.remote._move_abs_raw(440, 150)
        self.remote.moverel(10, -5)
        self.assertEqual(self.remote.last_pos, (450, 145))
        self.assertTrue(self.remote.pointer_info()['positionKnown'])

    def test_keymap_fd_and_modifier_masks(self):
        received = []
        self.client.keyboard.keymap.side_effect = lambda fmt, fd, size: received.append((fmt, os.pread(fd, size, 0)))
        self.client.upload_keymap(chord_symbols('ctrl+alt+super+shift+a'))
        self.assertEqual(received[0][0], 1)
        self.assertTrue(received[0][1].endswith(b'\0'))
        for symbol in chord_symbols('ctrl+alt+super+shift+a'):
            self.client.key(symbol, True)
        self.client.keyboard.modifiers.assert_called_with(77, 0, 0, 0)
        with self.assertRaises(RuntimeError): self.client.upload_keymap([ord('b')])
        for symbol in reversed(chord_symbols('ctrl+alt+super+shift+a')):
            self.client.key(symbol, False)
        self.client.keyboard.modifiers.assert_called_with(0, 0, 0, 0)
        self.assertFalse(self.client.held)

    def test_emergency_between_chord_events_releases_modifier(self):
        original = self.remote.keysym
        def emit(symbol, down):
            original(symbol, down)
            if symbol == 0xffe3 and down: self.remote.killed = True
        self.remote.keysym = emit
        with self.assertRaises(RuntimeError): self.remote.key('ctrl+a')
        self.assertFalse(self.client.held)
        self.assertEqual(self.client.keyboard.key.call_count, 2)
        self.assertEqual(self.client.keyboard.key.call_args.args[-1], 0)
        self.client.keyboard.modifiers.assert_called_with(0, 0, 0, 0)

    def test_geometry_change_invalidates_control(self):
        self.client.outputs[2]['logical_size'] = (900, 600)
        self.remote.check_capture_health()
        self.assertTrue(self.remote.capture_recovery_required)
        self.assertTrue(self.remote.display_session_restart_required)
        self.assertIsNone(self.remote.control.status()['owner'])

    def test_ambiguous_portal_geometry_is_rejected(self):
        self.remote.stream_size = (800, 600)
        self.remote.stream_position = None
        with self.assertRaises(RuntimeError): self.remote._portal_viewport()
        self.remote.stream_position = (0, 0)
        self.remote._portal_viewport()
        self.assertEqual(self.remote.viewport, (0, 0, 800, 600))


if __name__ == '__main__': unittest.main()
