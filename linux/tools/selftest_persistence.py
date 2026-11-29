#!/usr/bin/env python3
"""Regression checks for the combined RemoteDesktop/ScreenCast contract."""
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wayland_input as wi


class PersistenceTests(TestCase):
    def setUp(self):
        self.remote = wi.Remote()
        self.remote.session = '/session/test'
        self.remote._persist_ok = True

    def options(self, iface, method):
        with patch.object(self.remote, '_request',
                          side_effect=lambda i, m, builder, token: builder(token).unpack()[1]):
            return self.remote._sel(iface, method, {'types': wi.GLib.Variant('u', 1)}, 'test')

    def test_remote_desktop_requests_revocable_persistence(self):
        with patch.object(wi, '_load_token', return_value='saved-grant'):
            options = self.options('org.freedesktop.portal.RemoteDesktop', 'SelectDevices')
        self.assertEqual(options['persist_mode'], 2)
        self.assertEqual(options['restore_token'], 'saved-grant')

    def test_combined_screencast_never_sends_persistence(self):
        with patch.object(wi, '_load_token', return_value='saved-grant') as load:
            options = self.options('org.freedesktop.portal.ScreenCast', 'SelectSources')
        self.assertNotIn('persist_mode', options)
        self.assertNotIn('restore_token', options)
        self.assertTrue(self.remote._persist_ok)
        load.assert_not_called()

    def test_old_backend_retries_without_persistence(self):
        captured = []
        def request(iface, method, builder, token):
            options = builder(token).unpack()[1]
            captured.append(options)
            if len(captured) == 1:
                raise wi.GLib.GError('Remote desktop sessions cannot persist')
            return {'code': 0}
        with patch.object(wi, '_load_token', return_value=None), \
             patch.object(self.remote, '_request', side_effect=request):
            result = self.remote._sel('org.freedesktop.portal.RemoteDesktop',
                                      'SelectDevices', {}, 'test')
        self.assertEqual(result['code'], 0)
        self.assertNotIn('persist_mode', captured[1])
        self.assertFalse(self.remote._persist_ok)

    def test_rotated_token_replaces_previous_and_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory, 'restore_token')
            with patch.object(wi, 'TOKEN_FILE', str(token_file)):
                wi._save_token('first')
                wi._save_token('rotated')
                self.assertEqual(wi._load_token(), 'rotated')
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)

    def test_unusable_grant_is_retired_without_saving_replacement(self):
        for grant in ({'devices': 3}, {'streams': [(70, {})], 'devices': 2}):
            with tempfile.TemporaryDirectory() as directory:
                token_file = Path(directory, 'restore_token')
                with patch.object(wi, 'TOKEN_FILE', str(token_file)):
                    wi._save_token('previous')
                    wi._remember_usable_grant({**grant, 'restore_token': 'unusable'})
                    self.assertIsNone(wi._load_token())
                    retired = Path(str(token_file) + '.unusable')
                    self.assertEqual(retired.read_text(), 'previous')
                    self.assertEqual(retired.stat().st_mode & 0o777, 0o600)
                    wi._remember_usable_grant(grant)

    def test_usable_grant_rotates_token(self):
        with patch.object(wi, '_save_token') as save:
            wi._remember_usable_grant({'streams': [(70, {})], 'devices': 3,
                                      'restore_token': 'usable'})
        save.assert_called_once_with('usable')


if __name__ == '__main__':
    main()
