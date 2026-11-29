#!/usr/bin/env python3
import os
from pathlib import Path
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import computerctrl as cc
import desktop_accessibility as da
import visual_readback as vr
import accessibility_health as health


class ReadbackTests(TestCase):
    def test_unicode_typing_uses_verified_clipboard_in_accessible_field(self):
        backend=cc.Wayland()
        with patch.object(da,'focused_text',return_value={'id':'field'}), \
             patch.object(cc,'verified_text_input',side_effect=lambda text,send:send()), \
             patch.object(backend,'_checked_input') as send:
            backend.type('café 日本語 🙂 —')
            send.assert_called_once_with('paste','café 日本語 🙂 —','ctrl+v')

    def test_unicode_typing_without_field_refuses_before_any_input(self):
        backend=cc.Wayland()
        with patch.object(da,'focused_text',return_value=None),patch.object(backend,'_checked_input') as send:
            with self.assertRaisesRegex(RuntimeError,'No text was sent'):backend.type('café')
            send.assert_not_called()

    def test_expected_insert_and_selected_replacement(self):
        self.assertEqual(cc.expected_text_value({'value':'hello','caret':2},'X'),'heXllo')
        self.assertEqual(cc.expected_text_value({'value':'hello','caret':5,'selections':[[0,5]]},'world'),'world')
        self.assertEqual(cc.expected_text_value({'value':'日本語','caret':1},'🙂'),'日🙂本語')
        self.assertIsNone(cc.expected_text_value({'value':'abc','caret':-1},'x'))
        self.assertIsNone(cc.expected_text_value({'value':'abc','caret':3,'selections':[[0,0]]},'x'))

    def test_select_all_intent_checks_exact_result_despite_broken_bridge_range(self):
        before={'id':'id','value':'old','caret':3,'selections':[[0,0]]}
        with patch.object(cc.be,'_selection_intent',{'id':'id','value':'old'},create=True), \
             patch.object(da,'focused_text',return_value=before),patch.object(da,'read_text_target',return_value={'value':'oldNEW'}), \
             patch.object(cc.time,'monotonic',side_effect=[0,4]):
            with self.assertRaisesRegex(RuntimeError,'UNVERIFIED'):cc.verified_text_input('NEW',Mock())

    def test_changed_field_after_select_all_is_not_overwritten(self):
        before={'id':'id','value':'someone changed this','caret':0}
        with patch.object(cc.be,'_selection_intent',{'id':'id','value':'old'},create=True),patch.object(da,'focused_text',return_value=before):
            send=Mock()
            with self.assertRaisesRegex(RuntimeError,'Field changed'):cc.verified_text_input('NEW',send)
            send.assert_not_called()

    def test_accessibility_status_is_passive_and_enable_does_not_start_reader(self):
        from gi.repository import Gio
        bus=Mock();bus.call_sync.return_value.unpack.return_value=({'IsEnabled':True,'ScreenReaderEnabled':False},)
        with patch.object(Gio,'bus_get_sync',return_value=bus):
            self.assertTrue(health.status()['enabled'])
            self.assertEqual(bus.call_sync.call_count,1)
            self.assertEqual(bus.call_sync.call_args.args[3],'GetAll')
            bus.reset_mock();health.status(enable=True)
            self.assertEqual(bus.call_sync.call_args_list[0].args[3],'Set')
            self.assertEqual(bus.call_sync.call_args_list[0].args[4].unpack(),('org.a11y.Status','IsEnabled',True))

    def test_wrong_full_value_does_not_pass_by_containing_inserted_text(self):
        before={'id':'id','value':'old','caret':0}
        with patch.object(da,'focused_text',return_value=before), patch.object(da,'read_text_target',return_value={'value':'old NEW wrong'}), \
             patch.object(cc.time,'monotonic',side_effect=[0,4]):
            perform=Mock()
            with self.assertRaisesRegex(RuntimeError,'UNVERIFIED'):cc.verified_text_input('NEW',perform)
            perform.assert_called_once()

    def test_paste_is_still_sent_when_replacing_identical_selected_text(self):
        before={'id':'id','value':'same','caret':4,'selections':[[0,4]]}
        with patch.object(da,'focused_text',return_value=before),patch.object(da,'read_text_target',return_value={'value':'same'}):
            send=Mock();result=cc.verified_text_input('same',send)
            send.assert_called_once();self.assertTrue(result['verified'])

    def test_focused_cache_revalidates_and_avoids_tree_walk(self):
        target={'id':'id','role':'entry','name':'Field'}
        with patch.object(da,'_focused_target',target), patch.object(da,'read_text_target',return_value={**target,'value':'fresh'}), \
             patch.object(da,'snapshot') as snapshot:
            self.assertEqual(da.focused_text()['value'],'fresh');snapshot.assert_not_called()

    def test_invalid_focus_cache_falls_back_to_fresh_observation(self):
        with patch.object(da,'_focused_target',{'id':'old'}),patch.object(da,'read_text_target',side_effect=RuntimeError('changed')), \
             patch.object(da,'snapshot',return_value={'controls':[]}) as snapshot:
            self.assertIsNone(da.focused_text());snapshot.assert_called_once()

    def test_changed_regions_exclude_unrelated_static_text(self):
        before=Image.new('RGB',(800,600),'white');ImageDraw.Draw(before).text((10,20),'EXPECTED',fill='black')
        after=before.copy();ImageDraw.Draw(after).text((420,300),'new field text',fill='black')
        boxes=vr.changed_regions(before,after)
        self.assertTrue(boxes)
        self.assertTrue(all(box[0]>300 and box[1]>200 for box in boxes))
        with self.assertRaises(RuntimeError):vr.changed_regions(before,Image.new('RGB',(400,300)))

    def test_scene_change_is_not_text_readback(self):
        self.assertEqual(vr.changed_regions(Image.new('RGB',(800,600),'white'),Image.new('RGB',(800,600),'black')),[])

    def test_visual_path_performs_once_and_compares_local_before_text(self):
        before=Image.new('RGB',(500,200),'white');after=before.copy()
        ImageDraw.Draw(after).text((100,100),'expected',fill='black')
        backend=Mock();backend._last_capture={'captureId':'same'}
        frames=iter([before,after])
        def screenshot(path):next(frames).save(path);return True
        backend.screenshot.side_effect=screenshot
        with tempfile.TemporaryDirectory() as directory,patch.object(vr,'recognize',side_effect=['expected','']):
            send=Mock();result=vr.verify(backend,'expected',send,directory)
            send.assert_called_once();self.assertEqual(result['via'],'changed-region-ocr')

    def test_changed_capture_source_never_verifies(self):
        backend=Mock();backend._last_capture={'captureId':'old'}
        def capture(path):Image.new('RGB',(300,200),'white').save(path);return True
        backend.screenshot.side_effect=capture
        def send():backend._last_capture={'captureId':'new'}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError,'source changed'):vr.verify(backend,'expected',send,directory)

    def test_existing_text_does_not_verify_new_input_and_is_not_replayed(self):
        before=Image.new('RGB',(500,200),'white');after=before.copy()
        ImageDraw.Draw(after).text((100,100),'unrelated change',fill='black')
        backend=Mock();backend._last_capture={'captureId':'same'}
        count=0
        def capture(path):
            nonlocal count
            (before if count==0 else after).save(path);count+=1;return True
        backend.screenshot.side_effect=capture
        with tempfile.TemporaryDirectory() as directory,patch.object(vr,'recognize',return_value='expected'):
            send=Mock()
            with self.assertRaisesRegex(RuntimeError,'UNVERIFIED'):vr.verify(backend,'expected',send,directory,timeout=.15)
            send.assert_called_once()


if __name__=='__main__':main()
