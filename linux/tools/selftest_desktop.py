#!/usr/bin/env python3
"""Desktop correctness regressions; no real input or portal prompts."""
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest import TestCase, main
from unittest.mock import patch
from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import computerctrl as cc
import wayland_input as wi
import desktop_accessibility as da
import stream_frame as sf
import session_lock as sl


class DesktopTests(TestCase):
    def test_all_pointer_failures_propagate(self):
        backend = cc.Wayland()
        with patch.object(backend, 'map_pointer', side_effect=lambda x,y: (x,y)), \
             patch.object(backend, '_in', return_value={'error':'revoked'}):
            for method, args in [('move',(1,2)), ('click',(1,2)), ('drag',(1,2,3,4)),
                                 ('moverel',(1,2)), ('scroll',(1,))]:
                with self.subTest(method=method), self.assertRaises(RuntimeError):
                    getattr(backend, method)(*args)

    def test_partial_type_error_never_replays_in_keycode_mode(self):
        remote = wi.Remote()
        def emit(key, down):
            if key == ord('b') and down:
                raise wi.GLib.GError('Portal session closed')
        with patch.object(remote, 'keysym', side_effect=emit), patch.object(remote, 'keycode') as legacy:
            with self.assertRaises(wi.GLib.GError):
                remote.type('abc')
            legacy.assert_not_called()

    def test_interrupted_chord_releases_modifier(self):
        remote = wi.Remote()
        calls = []
        def emit(key, down):
            calls.append((key,down))
            if key == ord('a') and down:
                raise RuntimeError('emergency stop')
        with patch.object(remote, 'keysym', side_effect=emit):
            with self.assertRaises(RuntimeError):
                remote.key('ctrl+a')
        self.assertEqual(calls[-1], (wi.KEYSYMS['ctrl'], False))

    def test_interrupted_drag_releases_button(self):
        remote = wi.Remote()
        remote.started = True
        lease = remote.control.claim('test')
        with patch.object(remote, 'move', side_effect=[None, RuntimeError('stopped')]), \
             patch.object(remote, 'button') as button:
            with self.assertRaises(RuntimeError):
                wi.dispatch(remote, ['drag','1','2','30','40'], {'session':'test','lease':lease['leaseToken']})
        self.assertEqual(button.call_args_list[-1].args, ('left',False))

    def test_exact_unicode_readback_avoids_ocr_and_duplicate_input(self):
        target={'id':'a11y:0.0','role':'text','name':'Field','value':''}
        text='café 日本語 ✓'
        with patch.object(da,'focused_text',return_value=target), \
             patch.object(da,'read_text_target',return_value={**target,'value':text}), \
             patch.object(cc,'screen_text') as ocr:
            from unittest.mock import Mock
            send=Mock()
            self.assertEqual(cc.verified_text_input(text,send)['via'],'accessibility-readback')
            send.assert_called_once()
            ocr.assert_not_called()

    def test_screenshot_failure_does_not_reuse_old_marks(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(cc.be,'screenshot',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'screenshot unavailable'):
                cc.be.scan(str(Path(folder,'scan.png')))

    def test_region_targets_and_cache_output_are_correct(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def shot(out):
                Image.new('RGB',(200,100),'white').save(out)
                return True
            def ocr(path, **kwargs):
                with Image.open(path) as image:
                    self.assertEqual(image.size,(80,50))
                return [{'text':'Target','src':'ocr','x':10,'y':10,'w':20,'h':10,'cx':20,'cy':15,'conf':99}]
            with patch.object(cc,'MARKS_CACHE',str(root/'marks.json')), \
                 patch.object(cc,'SIG_CACHE',str(root/'sig')), \
                 patch.object(cc.be,'screenshot',side_effect=shot), \
                 patch.object(cc,'_ocr_one_pass',side_effect=ocr) as recognize:
                marks,_=cc.be.scan(str(root/'first.png'),region='40,20,80,50')
                self.assertEqual((marks[0]['cx'],marks[0]['cy']),(60,35))
                cc.be.scan(str(root/'second.png'),region='40,20,80,50')
                self.assertTrue((root/'second.png').exists())
                self.assertEqual(recognize.call_count,1)
                with self.assertRaises(ValueError):
                    cc.be.scan(str(root/'invalid.png'),region='180,90,80,50')

    def test_saved_png_roundtrips_exact_pixels(self):
        with tempfile.TemporaryDirectory() as folder:
            buf=sf.StreamFrameBuffer()
            buf._rgb=bytes([10,20,30,40,50,60])*2
            buf._w,buf._h,buf._ts=2,2,time.monotonic()
            out=Path(folder,'frame.png')
            self.assertTrue(buf.save_png(str(out),mask_hud=False)['ok'])
            with Image.open(out) as image:
                self.assertEqual(image.tobytes(),buf._rgb)
            self.assertEqual(out.stat().st_mode & 0o777,0o600)

    def test_stale_same_session_lock_is_replaced(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'COMPUTERCTRL_LOCK_PATH':str(Path(folder,'lock'))}):
            sl._write_exclusive(sl.lock_path(),{'sessionId':'desktop','pid':99999999})
            result=sl.acquire('desktop')
            self.assertTrue(result['fresh'])
            self.assertEqual(result['lock']['pid'],os.getpid())
            sl.release('desktop')

    def test_ended_session_does_not_serve_cached_screen(self):
        remote=wi.Remote()
        remote.alive=False
        self.assertEqual(wi.dispatch(remote,['frame','/unused.png'])['error'],'session_closed')
        backend=cc.Wayland()
        with patch.object(backend,'_in',return_value={'error':'session_closed'}), patch.object(cc,'sh') as portal:
            with self.assertRaises(RuntimeError): backend.screenshot('/tmp/unused.png')
            portal.assert_not_called()


if __name__ == '__main__':
    main()
