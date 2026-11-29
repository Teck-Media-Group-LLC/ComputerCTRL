#!/usr/bin/env python3
"""Window verification and screen-selection invariants without real input."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch
from PIL import Image
os.environ.setdefault('COMPUTERCTRL_BACKEND','x11')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import computerctrl as cc
import gnome_windows as gw
import wayland_input as wi
from observation_guard import make_guard, validate_guard


class WorkflowTests(TestCase):
    def test_ambiguous_window_does_not_touch_overview(self):
        windows=[{'name':'Same','id':'a','active':False},{'name':'Same','id':'b','active':False}]
        with patch.object(gw.accessibility,'snapshot',return_value={'windows':windows,'truncated':False}), \
             patch.object(gw,'overview') as overview:
            with self.assertRaisesRegex(RuntimeError,'ambiguous'):
                gw.focus_window('Same',Mock())
            overview.assert_not_called()

    def test_already_active_window_sends_no_input(self):
        window={'name':'Target','id':'a','active':True}
        with patch.object(gw.accessibility,'snapshot',return_value={'windows':[window],'truncated':False}), \
             patch.object(gw,'overview') as overview:
            send=Mock();result=gw.focus_window('Target',send)
            self.assertTrue(result['verified']);send.assert_not_called();overview.assert_not_called()

    def test_activation_requires_actual_target_focus(self):
        window={'name':'Target','id':'a11y:1.0@expected','active':False}
        preview=Mock();preview.queryComponent.return_value.grabFocus.return_value=True
        preview.getState.return_value.contains.return_value=True
        visible=False
        def overview(value=None):
            nonlocal visible
            if value is not None: visible=value
            return visible
        with patch.object(gw.accessibility,'snapshot',return_value={'windows':[window],'truncated':False}), \
             patch.object(gw.accessibility,'active_window',return_value={'id':'a11y:2.0@wrong'}), \
             patch.object(gw.accessibility,'_api',return_value=SimpleNamespace(STATE_FOCUSED=1)), \
             patch.object(gw,'_preview',return_value=preview), patch.object(gw,'overview',side_effect=overview):
            send=Mock()
            with self.assertRaisesRegex(RuntimeError,'did not become active'):
                gw.focus_window('Target',send,timeout=.001)
            send.assert_called_once_with('Return')
        self.assertFalse(visible)

    def test_window_switch_requires_live_authorization(self):
        with patch.object(cc,'be',SimpleNamespace(name='wayland',_in=lambda *a:{'inputAuthorised':False})), \
             patch.object(cc,'ensure_input_allowed'), patch.object(gw,'focus_window') as focus:
            with self.assertRaises(RuntimeError): cc.switchwin('Target')
            focus.assert_not_called()

    def remote(self):
        r=wi.Remote();r.started=True;r.alive=True
        r.streams=[(10,{'size':(100,80),'position':(0,0)}),(11,{'size':(200,100),'position':(100,0)})]
        r.stream=r.streams[0]
        return r

    def test_select_only_approved_screens_and_same_selection_is_idempotent(self):
        r=self.remote();original=r.capture_id
        with patch.object(r,'stop_frame_buffer') as stop:
            with self.assertRaises(ValueError):r.select_screen(9)
            self.assertEqual(r.select_screen(0)['captureId'],original)
            stop.assert_not_called()

    def test_switch_updates_capture_identity_and_capture_size(self):
        r=self.remote();original=r.capture_id
        frames=Mock();frames.request_fresh.return_value=True
        frames.meta.return_value={'width':400,'height':200}
        def start():r.frames=frames
        with patch.object(r,'stop_frame_buffer'),patch.object(r,'start_frame_buffer',side_effect=start):
            result=r.select_screen(1)
        self.assertEqual(result['selectedIndex'],1)
        self.assertNotEqual(result['captureId'],original)
        self.assertEqual(result['screens'][1]['captureSize'],[400,200])
        self.assertEqual(r.stream[0],11)

    def test_failed_new_capture_restores_previous_screen(self):
        r=self.remote();original=r.capture_id
        frames=Mock();frames.request_fresh.return_value=False
        def start():r.frames=frames
        with patch.object(r,'stop_frame_buffer'),patch.object(r,'start_frame_buffer',side_effect=start) as launch:
            with self.assertRaisesRegex(RuntimeError,'did not produce'):
                r.select_screen(1)
        self.assertEqual(r.selected_stream,0);self.assertEqual(r.stream[0],10)
        self.assertEqual(launch.call_count,2)
        self.assertNotEqual(r.capture_id,original)

    def test_same_pixels_on_different_screen_cannot_reuse_target(self):
        image=Image.new('RGB',(100,100),'white')
        guard=make_guard({'x':5,'y':5,'w':20,'h':20},image,scope='old-screen')
        with self.assertRaisesRegex(RuntimeError,'screen/session changed'):
            validate_guard(guard,image,scope='new-screen')

    def test_invalid_pointer_never_reaches_daemon(self):
        backend=cc.Wayland()
        with patch.object(backend,'_refresh_stream_geom',return_value={'size':[100,80]}), \
             patch.object(backend,'_checked_input') as send:
            for point in [(100,10),(-1,10),(float('nan'),10),(10,float('inf'))]:
                with self.assertRaises(ValueError):backend.click(*point)
            send.assert_not_called()

    def test_monitor_origin_scale_and_rotation_do_not_change_screenshot_coordinates(self):
        backend=cc.Wayland()
        cases=[([3840,2160],[-1920,0]),([1080,1920],[1536,-400]),([1920,1080],[0,0])]
        for size,origin in cases:
            with self.subTest(size=size,origin=origin), patch.object(backend,'_refresh_stream_geom',return_value={'size':size,'position':origin}):
                self.assertEqual(backend.map_pointer(100,200),(100,200))
                self.assertEqual(backend.map_pointer(size[0]-1,size[1]-1),(size[0]-1,size[1]-1))
                with self.assertRaises(ValueError):backend.map_pointer(size[0],size[1])

    def test_portal_boundary_scales_screenshot_pixels_to_logical_units(self):
        r=self.remote();r.session='/test';r.stream_size=(1536,864)
        r.frames=Mock();r.frames.meta.return_value={'width':1920,'height':1080}
        with patch.dict(os.environ,{'COMPUTERCTRL_PORTAL_COORDINATES':'logical'}), patch.object(r,'_call') as send:
            r._move_abs_raw(1794,445)
            self.assertEqual(send.call_args.args[2].unpack()[-2:],(1435.2,356.0))
            self.assertEqual(r.last_pos,(1794,445))
            r.moverel(125,-125)
            self.assertEqual(send.call_args.args[2].unpack()[-2:],(100.0,-100.0))

    def test_gnome_legacy_portal_edges_use_valid_anchor_and_logical_relative_motion(self):
        r=self.remote();r.session='/test';r.stream_size=(1536,864)
        r.frames=Mock();r.frames.meta.return_value={'width':1920,'height':1080}
        with patch.dict(os.environ,{'COMPUTERCTRL_PORTAL_COORDINATES':'gnome-legacy'}), patch.object(r,'_call') as send:
            r._move_abs_raw(1794,1000)
            self.assertEqual(send.call_args_list[0].args[2].unpack()[-2:],(1535.0,863.0))
            self.assertEqual(send.call_args_list[1].args[2].unpack()[-2:],(207.2,109.6))
            self.assertEqual(r.last_pos,(1794,1000))
            send.reset_mock();r._move_abs_raw(500,400)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[2].unpack()[-2:],(500.0,400.0))

    def test_portal_scale_uses_selected_source_and_never_adds_monitor_origin(self):
        r=self.remote();r._parse_stream_geometry((11,{'logical_size':(864,1536),'size':(1080,1920),'position':(-864,0)}))
        r.frames=Mock();r.frames.meta.return_value={'width':1080,'height':1920}
        self.assertEqual(r.to_portal_coordinates(1079,1919),(863.2,1535.2))


if __name__=='__main__':main()
