#!/usr/bin/env python3
"""Ownership, interruption and recovery contracts without real desktop input."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from control_lease import ControlLease, ControlError
import control_client as client
import wayland_input as wi


class ControlTests(TestCase):
    def setUp(self):
        self.clock = 10
        self.broker = ControlLease(now=lambda: self.clock)
        self.claim = self.broker.claim('alpha', label='First agent', ttl=5)
        self.token = self.claim['leaseToken']

    def test_other_agent_and_same_name_without_token_cannot_take_control(self):
        for session, token in [('beta', self.token), ('alpha', None), ('alpha', 'incorrect')]:
            with self.subTest(session=session, token=bool(token)):
                with self.assertRaises(ControlError): self.broker.claim(session, token)
                with self.assertRaises(ControlError): self.broker.require(session, token)

    def test_status_never_exposes_the_lease_token_or_renews(self):
        self.clock += 4
        status = self.broker.status('alpha', self.token)
        self.assertTrue(status['heldByCaller'])
        self.assertEqual(status['owner']['expiresInMs'], 1000)
        self.assertNotIn(self.token, json.dumps(status))
        self.clock += 1
        self.assertIsNone(self.broker.status()['owner'])

    def test_expiry_fences_queued_input_even_after_same_agent_reclaims(self):
        self.clock += 5
        with self.assertRaises(ControlError): self.broker.require('alpha', self.token)
        fresh = self.broker.claim('alpha', self.token)
        self.assertNotEqual(fresh['leaseToken'], self.token)
        with self.assertRaises(ControlError): self.broker.require('alpha', self.token)

    def test_release_and_broker_restart_fence_old_tokens(self):
        self.assertTrue(self.broker.release('alpha', self.token)['released'])
        fresh = self.broker.claim('beta')
        with self.assertRaises(ControlError): self.broker.release('alpha', self.token)
        self.assertTrue(self.broker.status('beta', fresh['leaseToken'])['heldByCaller'])
        restarted = ControlLease()
        self.assertNotEqual(restarted.epoch, self.broker.epoch)
        with self.assertRaises(ControlError): restarted.require('beta', fresh['leaseToken'])

    def test_sustained_typing_cannot_extend_lease_after_client_death(self):
        remote = wi.Remote(); remote.control = self.broker
        remote.control_context = {'session': 'alpha', 'lease': self.token}
        for _ in range(4):
            self.clock += 1
            remote.require_control()
        self.clock += 1
        with self.assertRaises(ControlError): remote.require_control()

    def test_eventual_expiry_counts_sleep_time(self):
        self.clock += 8 * 3600
        self.assertIsNone(self.broker.status()['owner'])

    def test_bad_ttl_does_not_change_owner(self):
        for ttl in [0, -1, 301, float('nan'), float('inf')]:
            with self.assertRaises(ControlError): self.broker.claim('alpha', self.token, ttl=ttl)
        self.assertTrue(self.broker.status('alpha', self.token)['heldByCaller'])

    def remote(self):
        remote = wi.Remote(); remote.started = True; remote.devices = 3; remote.session = '/test'
        remote.control = self.broker
        return remote, {'session':'alpha', 'lease':self.token}

    def test_legacy_mutations_and_accessibility_are_blocked_before_action(self):
        remote, _ = self.remote()
        with patch.object(wi, '_dispatch') as action:
            for command in [['key','Return'], ['ui_interact','id','name','role','click'], ['focus_window','Title'], ['paste','text']]:
                with self.assertRaises(ControlError): wi.dispatch(remote, command)
            action.assert_not_called()
        self.assertIsNone(remote.control_context)

    def test_cancel_between_events_releases_pressed_keys(self):
        remote, context = self.remote(); events=[]
        cancelled = False
        self.broker.cancelled = lambda _: cancelled
        def call(iface, method, params):
            nonlocal cancelled
            key, down = params.unpack()[-2:]
            if down: remote.require_control()
            events.append((key, down))
            if key == wi.KEYSYMS['ctrl'] and down: cancelled = True
        with patch.object(remote, '_call', side_effect=call):
            with self.assertRaises(ControlError): wi.dispatch(remote, ['key','ctrl+a'], context)
        self.assertEqual(events, [(wi.KEYSYMS['ctrl'], 1), (wi.KEYSYMS['ctrl'], 0)])

    def test_display_change_and_suspend_invalidate_observations_and_ownership(self):
        for reason in ['display-configuration-changed', 'suspend', 'resume']:
            remote, context = self.remote(); old = remote.capture_id
            remote.invalidate_capture(reason)
            self.assertNotEqual(remote.capture_id, old)
            self.assertTrue(remote.capture_recovery_required)
            with self.assertRaises(ControlError): wi.dispatch(remote, ['key','Return'], context)
            new = self.broker.claim('alpha')
            self.token = new['leaseToken']

    def test_recovery_reuses_permission_but_requires_new_valid_owner(self):
        remote, context = self.remote()
        remote.invalidate_capture('resume')
        with self.assertRaises(ControlError): wi.dispatch(remote, ['recover_capture'], context)
        fresh = self.broker.claim('alpha'); context['lease'] = fresh['leaseToken']
        frames = Mock(); frames.request_fresh.return_value = True
        frames.meta.return_value = {'running':True,'width':1920,'height':1080}
        with patch.object(remote, 'start') as consent, patch.object(remote, 'stop_frame_buffer'), \
             patch.object(remote, 'start_frame_buffer', side_effect=lambda: setattr(remote,'frames',frames)):
            self.assertTrue(wi.dispatch(remote, ['recover_capture'], context)['recovered'])
            consent.assert_not_called()
        self.assertFalse(remote.capture_recovery_required)

    def test_failed_recovery_keeps_input_blocked(self):
        remote, context = self.remote()
        with patch.object(remote, 'stop_frame_buffer'), patch.object(remote, 'start_frame_buffer'):
            with self.assertRaises(RuntimeError): wi.dispatch(remote, ['recover_capture'], context)
        with self.assertRaises(ControlError): wi.dispatch(remote, ['key','Return'], context)

    def test_display_change_cannot_be_cleared_by_reopening_stale_stream(self):
        remote, context = self.remote()
        remote.invalidate_capture('display-configuration-changed')
        remote.invalidate_capture('resume')
        fresh=self.broker.claim('alpha');context['lease']=fresh['leaseToken']
        with patch.object(remote,'start_frame_buffer') as start:
            with self.assertRaisesRegex(RuntimeError,'Resume screen access'):
                wi.dispatch(remote,['recover_capture'],context)
            start.assert_not_called()
        self.assertTrue(remote.capture_recovery_required)
        self.assertTrue(wi.dispatch(remote,['status'])['sessionRestartRequired'])

    def test_capture_size_change_is_detected_before_input(self):
        remote, context = self.remote()
        remote.capture_dimensions=(1920,1080)
        remote.frames=Mock();remote.frames.meta.return_value={'running':True,'width':1080,'height':1920}
        with patch.object(remote, 'key') as emit:
            with self.assertRaises(ControlError): wi.dispatch(remote, ['key','Return'], context)
            emit.assert_not_called()
        self.assertEqual(remote.capture_change_reason,'capture-size-changed')

    def test_receipts_and_cancellation_markers_share_private_runtime(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'COMPUTERCTRL_STATE_DIR':folder,'COMPUTERCTRL_SESSION_ID':'alpha'}):
            client.save_receipt({'leaseToken': self.token, 'leaseId': self.claim['owner']['leaseId']})
            self.assertEqual(client.receipt_path().stat().st_mode & 0o777, 0o600)
            client.cancel(self.claim['owner']['leaseId'])
            remote=wi.Remote();remote.control=self.broker
            # Actual broker marker consumption is scoped to that specific lease.
            actual=wi.Remote(); lease=actual.control.claim('local')
            client.cancel(lease['owner']['leaseId'])
            self.assertIsNone(actual.control.status()['owner'])
            new=actual.control.claim('local')
            client.cancel(lease['owner']['leaseId'])
            self.assertTrue(actual.control.status('local',new['leaseToken'])['heldByCaller'])


if __name__ == '__main__': main()
