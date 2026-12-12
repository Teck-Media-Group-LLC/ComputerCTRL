#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest import TestCase, main
from PIL import Image
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from artifact_check import inspect_artifact, wait_artifact


class ArtifactTests(TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path=Path(self.folder.name)/'export'

    def test_missing_baseline_then_delayed_valid_export(self):
        baseline=inspect_artifact(self.path)['revision']
        def write():
            time.sleep(.08); self.path.write_text('{"partial":')
            time.sleep(.15); self.path.write_text('{"done": true}')
        writer=threading.Thread(target=write);writer.start()
        try: result=wait_artifact(self.path,baseline,timeout=2,stable_for=.1,format='json')
        finally: writer.join()
        self.assertTrue(result['changedSinceBaseline']);self.assertTrue(result['structureVerified'])
        self.assertNotIn('done',json.dumps(result))

    def test_old_valid_export_is_not_new_success(self):
        self.path.write_text('{"done":true}')
        old=inspect_artifact(self.path)['revision']
        with self.assertRaisesRegex(RuntimeError,'UNVERIFIED'):
            wait_artifact(self.path,old,timeout=.15,stable_for=.05,format='json')

    def test_empty_and_malformed_exports_never_verify(self):
        for value in ['', 'broken']:
            self.path.write_text(value)
            with self.assertRaises(RuntimeError): wait_artifact(self.path,timeout=.1,stable_for=.05,format='json')

    def test_png_dimensions_and_corruption(self):
        Image.new('RGB',(43,27),'green').save(self.path,format='PNG')
        result=inspect_artifact(self.path,'png')
        self.assertEqual((result['width'],result['height']),(43,27))
        self.path.write_bytes(self.path.read_bytes()[:35])
        with self.assertRaises((OSError, ValueError)): inspect_artifact(self.path,'png')

    def test_fifo_is_rejected_without_blocking(self):
        os.mkfifo(self.path)
        with self.assertRaisesRegex(ValueError,'regular'): inspect_artifact(self.path)

    def test_rewrite_with_same_contents_has_new_revision(self):
        self.path.write_text('identical')
        before=inspect_artifact(self.path)
        replacement=self.path.with_suffix('.tmp');replacement.write_text('identical');replacement.replace(self.path)
        after=inspect_artifact(self.path)
        self.assertEqual(before['sha256'],after['sha256'])
        self.assertNotEqual(before['revision'],after['revision'])

    def test_file_mode_does_not_claim_structure_or_content_meaning(self):
        self.path.write_bytes(b'arbitrary')
        result=wait_artifact(self.path,timeout=.5,stable_for=.05)
        self.assertFalse(result['structureVerified']);self.assertFalse(result['changedSinceBaseline'])


if __name__=='__main__':main()
