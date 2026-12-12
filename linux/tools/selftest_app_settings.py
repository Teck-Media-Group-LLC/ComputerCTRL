#!/usr/bin/env python3
"""Offline self-tests for local settings, per-app permissions, audit log, and Control Center."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

LINUX_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = LINUX_DIR.parent
sys.path.insert(0, str(LINUX_DIR))

import app as cc_app
import input_style
import settings_store


class SettingsAndPermissionsTest(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'state'
        self.env_patch = patch.dict(
            os.environ,
            {
                'COMPUTERCTRL_STATE_DIR': str(self.state),
                'COMPUTERCTRL_INPUT_STYLE': '',
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_defaults_and_private_permissions(self):
        cfg = settings_store.load_settings()
        self.assertTrue(cfg['allowAnyApplication'])
        self.assertIn('bitwarden', cfg['blockedApplications'])
        self.assertEqual(cfg['inputStyle'], 'robot')
        self.assertEqual(cfg['defaultLeaseTtl'], 60)

        saved = settings_store.update_settings({
            'defaultLeaseTtl': 999,
            'inputStyle': 'human',
            'waylandInputMode': 'invalid-value',
        })
        self.assertEqual(saved['defaultLeaseTtl'], 300)
        self.assertEqual(saved['inputStyle'], 'human')
        self.assertEqual(saved['waylandInputMode'], 'auto')

        file_mode = stat.S_IMODE(settings_store.settings_path().stat().st_mode)
        dir_mode = stat.S_IMODE(self.state.stat().st_mode)
        self.assertEqual(file_mode, 0o600)
        self.assertEqual(dir_mode, 0o700)

    def test_input_style_reads_saved_settings_and_env_overrides(self):
        settings_store.update_settings({'inputStyle': 'human'})
        self.assertTrue(input_style.is_human())
        with patch.dict(os.environ, {'COMPUTERCTRL_INPUT_STYLE': 'robot'}):
            self.assertFalse(input_style.is_human())

    def test_blocked_apps_refused_even_when_allow_any_enabled(self):
        verdict = settings_store.check_app_permission('Bitwarden', 'Vault — Bitwarden')
        self.assertFalse(verdict['allowed'])
        self.assertEqual(verdict['code'], 'app_blocked')

        verdict_title = settings_store.check_app_permission('firefox', 'KeePassXC Database')
        self.assertFalse(verdict_title['allowed'])
        self.assertEqual(verdict_title['code'], 'app_blocked')

    def test_per_app_allowlist_and_approval_flow(self):
        settings_store.update_settings({'allowAnyApplication': False})
        unknown = settings_store.check_app_permission(None, None)
        self.assertFalse(unknown['allowed'])
        self.assertEqual(unknown['code'], 'app_unknown')

        denied = settings_store.check_app_permission('firefox', 'Home')
        self.assertFalse(denied['allowed'])
        self.assertEqual(denied['code'], 'app_not_approved')

        settings_store.record_pending_approval('firefox', 'Home', 'agent-1')
        self.assertEqual(len(settings_store.list_pending_approvals()), 1)

        settings_store.approve_application('firefox')
        self.assertEqual(settings_store.list_pending_approvals(), [])
        allowed = settings_store.check_app_permission('Firefox', 'Home')
        self.assertTrue(allowed['allowed'])

        settings_store.revoke_application('firefox')
        self.assertFalse(settings_store.check_app_permission('firefox', 'Home')['allowed'])

    def test_audit_log_redacts_sensitive_input_and_is_private(self):
        secret = 'super-secret-password-123!'
        settings_store.record_audit('type', session='s1', ok=True, app='firefox', args=[secret])
        settings_store.record_audit('paste', session='s1', ok=False, app='firefox', args=[secret], error=secret)
        raw = settings_store.audit_log_path().read_text(encoding='utf-8')
        self.assertNotIn(secret, raw)
        self.assertIn('redacted', raw)
        self.assertEqual(stat.S_IMODE(settings_store.audit_log_path().stat().st_mode), 0o600)
        entries = settings_store.read_audit(limit=10)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]['verb'], 'paste')
        self.assertEqual(entries[1]['verb'], 'type')

    def test_wayland_dispatch_enforces_app_permissions_and_settings_verbs(self):
        try:
            import wayland_input as wi
            from control_lease import ControlError, ControlLease
        except ImportError:
            self.skipTest('PyGObject not available')

        remote = Mock()
        remote.alive = True
        remote.started = True
        remote.killed = False
        remote.frames = None
        remote.control = ControlLease()
        remote.control_context = None
        remote.check_capture_health = Mock()
        remote.require_control = Mock()
        remote.click = Mock()

        # 1. Blocked app prevents click
        with patch.object(wi, '_active_app_context', return_value=('1Password', '1Password')):
            with self.assertRaises(ControlError) as ctx:
                wi.dispatch(remote, ['click', '10', '20'], {'session': 'agent-a'})
            self.assertEqual(ctx.exception.code, 'app_blocked')
        remote.click.assert_not_called()

        # 2. Per-app approval denies unapproved app and queues pending approval
        wi.dispatch(remote, ['settings_set', json.dumps({'allowAnyApplication': False})])
        with patch.object(wi, '_active_app_context', return_value=('gedit', 'Notes')):
            with self.assertRaises(ControlError) as ctx:
                wi.dispatch(remote, ['click', '10', '20'], {'session': 'agent-a'})
            self.assertEqual(ctx.exception.code, 'app_not_approved')
        self.assertEqual(settings_store.list_pending_approvals()[0]['app'], 'gedit')

        # 3. Approving allows click and writes audit entry
        settings_store.approve_application('gedit')
        with patch.object(wi, '_active_app_context', return_value=('gedit', 'Notes')):
            wi.dispatch(remote, ['click', '10', '20'], {'session': 'agent-a'})
        remote.click.assert_called_once()
        self.assertEqual(settings_store.read_audit(limit=1)[0]['verb'], 'click')

        # 4. clear_kill clears latched flag
        remote.killed = True
        cleared = wi.dispatch(remote, ['clear_kill'])
        self.assertFalse(cleared['killed'])
        self.assertFalse(remote.killed)

    def test_app_helpers_and_status_formatting(self):
        snippets = cc_app.mcp_config_snippets('/usr/bin/computerctrl-mcp')
        parsed = json.loads(snippets['json'])
        self.assertEqual(parsed['mcpServers']['computerctrl']['command'], '/usr/bin/computerctrl-mcp')
        self.assertIn('/usr/bin/computerctrl-mcp', snippets['claudeCli'])
        self.assertIn('/usr/bin/computerctrl-mcp', snippets['toml'])

        headline, _, severity = cc_app.format_status_summary({'killed': True}, 'active')
        self.assertEqual(severity, 'error')
        self.assertIn('Emergency stop', headline)

        headline, _, severity = cc_app.format_status_summary(
            {'inputAuthorised': True, 'inputBackend': 'portal'}, 'active'
        )
        self.assertEqual(severity, 'ok')
        self.assertIn('Ready', headline)

        for theme in ('light', 'dark'):
            for accent in ('tiffany', 'periwinkle', 'sage', 'ink'):
                css = cc_app.build_css(theme, accent)
                self.assertIn(b'.cc-rail', css)
                self.assertIn(b'.cc-kpi-strip', css)
        icon = cc_app.find_icon_path('computerctrl.svg')
        self.assertIsNotNone(icon)
        self.assertIn('#141517', icon.read_text(encoding='utf-8'))

    def test_flake_packaging_files_are_real_and_synced(self):
        for name in ('LICENSE', 'THIRD_PARTY_NOTICES.md', 'VERSION'):
            linux_file = LINUX_DIR / name
            root_file = REPO_ROOT / name
            self.assertTrue(linux_file.is_file(), f'missing {linux_file}')
            self.assertFalse(linux_file.is_symlink(), f'{linux_file} must not escape flake via symlink')
            self.assertEqual(linux_file.read_bytes(), root_file.read_bytes(), f'{name} out of sync')

    def test_keysym_aliases_and_compact_jpeg_frames(self):
        try:
            import stream_frame
            import wayland_input as wi
        except ImportError:
            self.skipTest('PyGObject not available')

        self.assertEqual(wi.named_keysym('Super_L'), 0xffeb)
        self.assertEqual(wi.named_keysym('super_l'), 0xffeb)
        self.assertEqual(wi.named_keysym('Control_L'), 0xffe3)
        self.assertEqual(wi.named_keysym('esc'), 0xff1b)
        self.assertEqual(wi.named_keysym('KP_Enter'), 0xff8d)

        buf = stream_frame.StreamFrameBuffer()
        w, h = 1280, 720
        buf._w, buf._h = w, h
        buf._rgb = bytes([40, 80, 120]) * (w * h)
        buf._ts = 1.0
        buf._checked_ts = 1.0

        png_path = Path(self.tmp.name) / 'out.png'
        jpg_path = Path(self.tmp.name) / 'out.jpg'
        png_res = buf.save_png(str(png_path), mask_hud=False)
        jpg_res = buf.save_png(str(jpg_path), mask_hud=False, image_format='jpeg', max_width=640)
        self.assertTrue(png_res['ok'])
        self.assertTrue(jpg_res['ok'])
        self.assertEqual(jpg_res['mimeType'], 'image/jpeg')
        self.assertEqual(jpg_res['width'], 640)
        self.assertEqual(jpg_res['height'], 360)
        self.assertEqual(jpg_res['screenSize'], [1280, 720])
        self.assertEqual(jpg_res['coordinateScale'], 2.0)
        self.assertEqual(jpg_path.read_bytes()[:2], b'\xff\xd8')

    def test_screen_glow_spectrum_and_phase_resolution(self):
        import screen_glow

        loop = screen_glow.build_seamless_loop(screen_glow.SPECTRUM_STOPS)
        self.assertEqual(len(loop), screen_glow.LOOP_STOPS)
        c0 = screen_glow.sample_loop(loop, 0.0)
        c1 = screen_glow.sample_loop(loop, 1.0)
        for ch in range(3):
            self.assertAlmostEqual(c0[ch], c1[ch], places=5)

        active_status = {
            'daemonAlive': True,
            'inputAuthorised': True,
            'killed': False,
            'control': {'owner': {'session': 'agent-1', 'label': 'Agent'}},
        }
        idle_status = {
            'daemonAlive': True,
            'inputAuthorised': True,
            'killed': False,
            'control': {'owner': None},
        }
        self.assertEqual(screen_glow.resolve_phase(active_status, {'screenGlow': 'active'}), ('acting', False))
        self.assertEqual(screen_glow.resolve_phase(idle_status, {'screenGlow': 'active'}), ('idle', False))
        self.assertEqual(screen_glow.resolve_phase(idle_status, {'screenGlow': 'always'}), ('ready', False))
        self.assertEqual(screen_glow.resolve_phase(active_status, {'screenGlow': 'static'}), ('acting', True))
        self.assertEqual(screen_glow.resolve_phase(active_status, {'screenGlow': 'off'}), ('idle', True))
        self.assertEqual(
            screen_glow.resolve_phase(idle_status, {'screenGlow': 'active'}, pending_count=1),
            ('approval', False),
        )
        killed_status = {**idle_status, 'killed': True}
        self.assertEqual(screen_glow.resolve_phase(killed_status, {'screenGlow': 'active'}), ('stopped', True))


if __name__ == '__main__':
    main()
