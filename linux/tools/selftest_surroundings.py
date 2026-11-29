#!/usr/bin/env python3
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest import TestCase, main
from unittest.mock import Mock, patch
from PIL import Image
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pointer_surroundings import RegionObserver
from stream_frame import StreamFrameBuffer
import wayland_input as wi


class SurroundingsTests(TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.path=str(Path(self.folder.name)/'crop.png')
        self.buffer=StreamFrameBuffer();self.buffer._w=200;self.buffer._h=120
        self.buffer._rgb=Image.new('RGB',(200,120),'white').tobytes();self.buffer._ts=time.monotonic()

    def test_edge_crop_has_correct_pixel_origin_and_dimensions(self):
        result=self.buffer.save_png(self.path,center=(199,119),crop_size=(100,80))
        self.assertTrue(result['ok']);self.assertEqual(result['region'],[149,79,51,41])
        with Image.open(self.path) as image:self.assertEqual(image.size,(51,41))
        self.assertEqual(result['screenSize'],[200,120])

    def test_invalid_anchor_or_size_cannot_create_a_crop(self):
        for center,size in [((-1,0),(100,80)),((200,20),(100,80)),((20,20),(5000,80))]:
            self.assertFalse(self.buffer.save_png(self.path,center=center,crop_size=size)['ok'])
        self.assertFalse(Path(self.path).exists())

    def frame(self):
        result=self.buffer.save_png(self.path,center=(100,60),crop_size=(128,100))
        return {**result,'captureId':'a','screenIndex':0,'pointer':{'observed':False},'anchor':{'x':100,'y':60,'source':'explicit-coordinate'}}

    def test_offsets_nearby_targets_and_reuses_only_identical_frames(self):
        backend=Mock();backend._in.side_effect=lambda *args:self.frame()
        recognize=Mock(return_value=[{'text':'Field','x':50,'y':40,'w':30,'h':20,'conf':95}])
        observer=RegionObserver()
        first=observer.observe(backend,self.path,100,60,recognize=recognize)
        target=first['targets'][0]
        self.assertEqual(target['bounds'],[86,50,30,20]);self.assertTrue(target['containsAnchor'])
        self.assertFalse(first['focusVerified']);self.assertFalse(first['pointer']['observed'])
        second=observer.observe(backend,self.path,100,60,recognize=recognize)
        self.assertTrue(second['ocrCacheHit']);self.assertEqual(second['grid']['changedCellCount'],0)
        recognize.assert_called_once()
        pixels=Image.frombytes('RGB',(200,120),self.buffer._rgb);pixels.putpixel((100,60),(0,0,0));self.buffer._rgb=pixels.tobytes()
        third=observer.observe(backend,self.path,100,60,recognize=recognize)
        self.assertFalse(third['ocrCacheHit']);self.assertEqual(third['grid']['changedCellCount'],1)
        self.assertEqual(recognize.call_count,2)

    def test_new_capture_scope_invalidates_identical_pixel_cache(self):
        observer=RegionObserver();backend=Mock();recognize=Mock(return_value=[])
        backend._in.side_effect=lambda *args:self.frame()
        observer.observe(backend,self.path,100,60,recognize=recognize)
        backend._in.side_effect=lambda *args:{**self.frame(),'captureId':'b'}
        result=observer.observe(backend,self.path,100,60,recognize=recognize)
        self.assertTrue(result['grid']['reset']);self.assertEqual(recognize.call_count,2)

    def test_no_ocr_mode_and_incomplete_anchor_validation(self):
        observer=RegionObserver();backend=Mock();backend._in.side_effect=lambda *args:self.frame();recognize=Mock()
        result=observer.observe(backend,self.path,100,60,ocr=False,recognize=recognize)
        recognize.assert_not_called();self.assertEqual(result['targets'],[])
        with self.assertRaises(ValueError):observer.observe(backend,self.path,100,None)

    def remote(self):
        r=wi.Remote();r.started=True;r.session='/test';r.frames=Mock()
        r.frames.meta.return_value={'running':True,'width':200,'height':120}
        return r

    def test_unknown_and_expired_pointer_anchors_are_refused_without_input(self):
        r=self.remote()
        self.assertFalse(r.pointer_info()['positionKnown']);self.assertFalse(r.pointer_info()['observed'])
        with patch.object(r,'move') as move:
            result=wi.dispatch(r,['frame_region',self.path,'auto','auto','100','100'])
            self.assertEqual(result['error'],'pointer_anchor_unavailable');move.assert_not_called()
        r.last_pos_at=time.monotonic()-31;r.last_pos_scope=r.capture_id
        self.assertEqual(wi.dispatch(r,['frame_region',self.path,'auto','auto','100','100'])['error'],'pointer_anchor_unavailable')

    def test_explicit_observation_needs_no_control_lease_and_allows_emergency_stop(self):
        r=self.remote();r.killed=True;r.frames.save_png.return_value={'ok':True}
        result=wi.dispatch(r,['frame_region',self.path,'100','60','100','100'])
        self.assertTrue(result['ok']);self.assertEqual(result['anchor']['source'],'explicit-coordinate')
        self.assertIsNone(r.control.status()['owner'])

    def test_pointer_identity_is_invalid_after_capture_change(self):
        r=self.remote();r.last_pos_at=time.monotonic();r.last_pos_scope=r.capture_id
        self.assertTrue(r.pointer_info()['positionKnown'])
        r.capture_id='different';self.assertFalse(r.pointer_info()['positionKnown'])

    def test_failed_movement_invalidates_the_previous_anchor(self):
        r=self.remote();r.last_pos_at=time.monotonic();r.last_pos_scope=r.capture_id
        with patch.object(r,'_call',side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):r._move_abs_raw(50,50)
        self.assertFalse(r.pointer_info()['positionKnown'])

    def test_revisiting_regions_and_image_only_probes_preserve_ocr(self):
        observer=RegionObserver();backend=Mock();recognize=Mock(return_value=[])
        def frame(*args):return {**self.frame(),'region':[int(args[2]),10,128,100]}
        backend._in.side_effect=frame
        observer.observe(backend,self.path,50,60,recognize=recognize)
        observer.observe(backend,self.path,80,60,recognize=recognize)
        result=observer.observe(backend,self.path,50,60,recognize=recognize)
        self.assertTrue(result['ocrCacheHit']);self.assertFalse(result['grid']['reset'])
        observer.observe(backend,self.path,50,60,ocr=False,recognize=recognize)
        self.assertTrue(observer.observe(backend,self.path,50,60,recognize=recognize)['ocrCacheHit'])
        self.assertEqual(recognize.call_count,2)
        for x in range(20):observer.observe(backend,self.path,x,60,recognize=recognize)
        self.assertEqual(len(observer.regions),8)

    def test_processing_time_counts_towards_observation_age(self):
        backend=Mock();backend._in.side_effect=lambda *args:self.frame()
        def slow(path):time.sleep(.03);return []
        result=RegionObserver().observe(backend,self.path,100,60,recognize=slow)
        self.assertGreaterEqual(result['frameAgeMs']-result['sourceFrameAgeMs'],25)
        self.assertGreater(result['completedAt'],result['observedAt'])

    def test_wait_observes_changes_without_input_and_returns_timeout_evidence(self):
        observer=RegionObserver();backend=Mock();n=0
        def frame(*args):
            nonlocal n
            n+=1;self.buffer._rgb=Image.new('RGB',(200,120),'white' if n==1 else 'black').tobytes()
            return self.frame()
        backend._in.side_effect=frame
        recognize=Mock(side_effect=[[],[{'text':'Ready','x':10,'y':10,'w':30,'h':10}]])
        result=observer.observe(backend,self.path,100,60,recognize=recognize,wait_text='Ready')
        self.assertTrue(result['wait']['matched']);self.assertEqual(result['wait']['attempts'],2)
        result=observer.observe(backend,self.path,100,60,recognize=recognize,wait_text='Absent',timeout=.06)
        self.assertFalse(result['wait']['matched']);self.assertTrue(Path(result['artifact']).exists())
        self.assertTrue(all(call.args[0]=='frame_region' for call in backend._in.call_args_list))

    def test_wait_refuses_changed_scope(self):
        backend=Mock();n=0
        def frame(*args):
            nonlocal n
            n+=1;return {**self.frame(),'captureId':str(n)}
        backend._in.side_effect=frame
        with self.assertRaisesRegex(RuntimeError,'source or anchor changed'):
            RegionObserver().observe(backend,self.path,100,60,recognize=lambda _:[],wait_text='Ready')

    def test_image_only_changes_cannot_reuse_stale_ocr(self):
        observer=RegionObserver();backend=Mock();backend._in.side_effect=lambda *args:self.frame()
        recognize=Mock(side_effect=[[{'text':'Old','x':0,'y':0,'w':20,'h':10}],
                                    [{'text':'New','x':0,'y':0,'w':20,'h':10}]])
        observer.observe(backend,self.path,100,60,recognize=recognize)
        self.buffer._rgb=Image.new('RGB',(200,120),'black').tobytes()
        observer.observe(backend,self.path,100,60,ocr=False,recognize=recognize)
        result=observer.observe(backend,self.path,100,60,recognize=recognize)
        self.assertFalse(result['ocrCacheHit']);self.assertEqual(result['targets'][0]['text'],'New')


if __name__=='__main__':main()
