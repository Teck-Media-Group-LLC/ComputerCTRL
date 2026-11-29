#!/usr/bin/env python3
"""Regression tests for the measured second-pass improvements."""
import io
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch
from contextlib import redirect_stdout
from PIL import Image, ImageDraw
os.environ.setdefault('COMPUTERCTRL_BACKEND','x11')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import computerctrl as cc
import desktop_accessibility as da
from observation_guard import make_guard, validate_guard
from stream_frame import StreamFrameBuffer


class ResearchTests(TestCase):
    def test_visual_target_ignores_changes_elsewhere_but_rejects_movement(self):
        image=Image.new('RGB',(200,100),'white')
        ImageDraw.Draw(image).text((20,20),'Apply test',fill='black')
        mark={'x':20,'y':20,'w':70,'h':15}
        guard=make_guard(mark,image,window='window-a',screen_size=image.size)
        outside=image.copy();ImageDraw.Draw(outside).rectangle((120,50,180,90),fill='black')
        validate_guard(guard,outside,window='window-a')
        moved=Image.new('RGB',(200,100),'white');ImageDraw.Draw(moved).text((30,20),'Apply test',fill='black')
        with self.assertRaisesRegex(RuntimeError,'pixels changed'):
            validate_guard(guard,moved,window='window-a')
        with self.assertRaisesRegex(RuntimeError,'window changed'):
            validate_guard(guard,image,window='window-b')
        with self.assertRaisesRegex(RuntimeError,'geometry changed'):
            validate_guard(guard,Image.new('RGB',(400,200)),window='window-a')
        guard['at']-=31
        with self.assertRaisesRegex(RuntimeError,'expired'):
            validate_guard(guard,image,window='window-a')

    def test_crop_target_keeps_original_screen_coordinates(self):
        image=Image.new('RGB',(200,100),'white');ImageDraw.Draw(image).text((65,40),'Save',fill='black')
        cropped=image.crop((40,20,140,80))
        guard=make_guard({'x':65,'y':40,'w':30,'h':12},cropped,(40,20),'window')
        self.assertEqual(validate_guard(guard,image,'window'),0)

    def test_same_label_replacement_has_different_identity(self):
        old=SimpleNamespace(app=SimpleNamespace(bus_name=':1.7'),path='/old',get_process_id=lambda:100)
        replacement=Mock()
        replacement.app.bus_name=':1.7';replacement.path='/new';replacement.get_process_id.return_value=100
        root=Mock();root.getChildAtIndex.return_value=replacement
        api=Mock();api.Registry.getDesktop.return_value=root
        with patch.object(da,'_api',return_value=api):
            with self.assertRaisesRegex(RuntimeError,'identity changed'):
                da.resolve_target(da.target_id(old,[0]))
        replacement.queryAction.assert_not_called()

    def test_wrong_focus_fails_before_typing(self):
        view={'windows':[{'name':'Other','active':True}],'controls':[]}
        with patch.object(da,'snapshot',return_value=view), patch.object(cc.be,'type') as send, \
             patch.object(cc,'_FOCUS_EXPECTATION',(None,None)):
            with self.assertRaisesRegex(RuntimeError,'Focus changed'):
                cc.main(['type','private text','--expect-window','Expected'])
            send.assert_not_called()

    def test_persistent_main_resets_command_local_options(self):
        with patch.object(cc,'load_marks',return_value=[]), redirect_stdout(io.StringIO()):
            cc._HUMANIZE_OVERRIDE=True
            cc._HOVER_MS_OVERRIDE=1000
            cc._FOCUS_EXPECTATION=('old window','old field')
            cc.main(['find','absent'])
        self.assertIsNone(cc._HUMANIZE_OVERRIDE)
        self.assertIsNone(cc._HOVER_MS_OVERRIDE)
        self.assertEqual(cc._FOCUS_EXPECTATION,(None,None))

    def test_explicit_pixel_click_is_not_redirected_by_cached_marks(self):
        with patch.object(cc,'pointer_click',return_value={'at':[30,40]}) as click, \
             patch.object(cc,'prepare_tiny_target') as rescan:
            cc.guarded_raw_click(30,40)
            click.assert_called_once_with(30,40,'left',False)
            rescan.assert_not_called()

    def test_capture_waits_for_poll_after_input_and_status_stays_passive(self):
        buffer=StreamFrameBuffer();buffer._running=True;buffer._rgb=b'rgb'
        buffer._ts=buffer._checked_ts=time.monotonic()-1
        buffer.touch(after_input=True)
        expiry=buffer._active_until
        buffer.meta();self.assertEqual(buffer._active_until,expiry)
        self.assertFalse(buffer.request_fresh(timeout=.01))
        def fresh():
            time.sleep(.02)
            with buffer._fresh:
                buffer._checked_ts=time.monotonic();buffer._fresh.notify_all()
        thread=threading.Thread(target=fresh);thread.start()
        self.assertTrue(buffer.request_fresh(timeout=.2));thread.join()
        buffer.stop()
        self.assertFalse(buffer.request_fresh(timeout=.01))

    def test_capture_worker_releases_owned_fd_on_failure(self):
        read,write=os.pipe();buffer=StreamFrameBuffer()
        try:
            with patch.object(buffer,'_run',side_effect=RuntimeError('pipeline failed')):
                buffer._run_owned(1,read)
            with self.assertRaises(OSError):os.fstat(read)
            self.assertIn('pipeline failed',buffer.meta()['error'])
        finally: os.close(write)

    def test_filling_existing_value_does_not_retype(self):
        field={'id':'target','name':'Field','role':'text','enabled':True}
        with patch.object(cc,'BACKEND','wayland'), patch.object(cc,'ensure_input_allowed'), \
             patch.object(cc,'be',SimpleNamespace(_in=lambda *a:{'inputAuthorised':True}, _checked_input=lambda *a:None)), \
             patch.object(da,'snapshot',return_value={'controls':[field],'windows':[]}), \
             patch.object(da,'interact'), patch.object(da,'read_text_target',return_value={'value':'same'}), \
             patch.object(cc,'guarded_key') as key, patch.object(cc,'guarded_type') as type_text, \
             redirect_stdout(io.StringIO()):
            cc.fill('Field','same')
            key.assert_not_called();type_text.assert_not_called()

    def test_clearing_text_requires_empty_readback(self):
        before={'id':'target','value':'old'}
        with patch.object(da,'focused_text',return_value=before), \
             patch.object(da,'read_text_target',return_value={'value':'ol'}), \
             patch.object(cc.time,'monotonic',side_effect=[0,4]):
            with self.assertRaisesRegex(RuntimeError,'UNVERIFIED'):
                cc.verified_text_input('',lambda:None)
        with patch.object(da,'focused_text',return_value=before), \
             patch.object(da,'read_text_target',return_value={'value':''}):
            self.assertTrue(cc.verified_text_input('',lambda:None)['verified'])


if __name__=='__main__':main()
