#!/usr/bin/env python3
"""Display-free input failure and verification regression tests."""
import sys
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import computerctrl as cc
import wayland_input as wi

class DeliveryTests(TestCase):
    def test_daemon_errors_raise(self):
        backend = cc.Wayland()
        for result in ({'error': 'daemon_not_running'}, {'ok': False, 'error': 'killed'}, 'err auth'):
            with patch.object(backend, '_in', return_value=result):
                with self.assertRaises(RuntimeError): backend.key('Return')
    def test_no_duplicate_text_is_proof(self):
        with patch.object(cc, 'screen_text', return_value='alreadyhere'):
            with self.assertRaisesRegex(RuntimeError, 'UNVERIFIED'):
                cc.verify_screen_text('here', before='alreadyhere', timeout=0)
    def test_new_text_is_proof(self):
        with patch.object(cc, 'screen_text', return_value='shellproof6210'):
            self.assertTrue(cc.verify_screen_text('proof6210', before='shell')['verified'])
    def test_missing_text_fails(self):
        with patch.object(cc, 'screen_text', return_value='shell'):
            with self.assertRaises(RuntimeError): cc.verify_screen_text('missing', timeout=0)
    def test_blank_text_fails(self):
        with self.assertRaises(RuntimeError): cc.verify_screen_text('  ')
    def test_control_character_symbols(self):
        self.assertEqual(wi.char_to_keysym('\n'), 0xff0d)
        self.assertEqual(wi.char_to_keysym('\t'), 0xff09)
    def test_status_requires_keyboard_grant(self):
        remote = wi.Remote()
        remote.started = True
        remote.session = '/test'
        self.assertFalse(wi.dispatch(remote, ['status'])['inputAuthorised'])
        remote.devices = 1
        self.assertTrue(wi.dispatch(remote, ['status'])['inputAuthorised'])
        remote.alive = False
        self.assertFalse(wi.dispatch(remote, ['status'])['inputAuthorised'])
    def test_unknown_chord_cannot_press_partial_modifiers(self):
        remote = wi.Remote()
        with patch.object(remote, 'keysym') as emit:
            with self.assertRaises(ValueError): remote.key('ctrl+NotAKey')
            emit.assert_not_called()

if __name__ == '__main__': main()
