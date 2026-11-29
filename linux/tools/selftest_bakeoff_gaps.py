#!/usr/bin/env python3
"""Offline coverage for the 2026-09 bakeoff gap port; uses fake backends only."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('COMPUTERCTRL_BACKEND', 'x11')
import computerctrl as cc

passed = failed = 0
def check(name, condition, detail=''):
    global passed, failed
    if condition:
        passed += 1; print(f'  ok  {name}')
    else:
        failed += 1; print(f'FAIL  {name} {detail}')

class FakeBackend:
    name = 'x11'
    def __init__(self): self.ops = []
    def click(self, *args, **kwargs): self.ops.append(('click', args, kwargs))
    def key(self, key): self.ops.append(('key', key))
    def type(self, text): self.ops.append(('type', text))

print('computerctrl bakeoff-gap self-test\n' + '-' * 40)
saved_be, saved_cache, saved_gate = cc.be, cc.MARKS_CACHE, cc.ensure_input_allowed
cc.ensure_input_allowed = lambda: None
with tempfile.TemporaryDirectory(prefix='cctrl_gaps_') as tmp:
    cc.MARKS_CACHE = os.path.join(tmp, 'marks.json')
    json.dump([{'id': 1, 'text': 'Name', 'x': 10, 'y': 20, 'w': 40, 'h': 14, 'cx': 30, 'cy': 27, 'src': 'ocr'}], open(cc.MARKS_CACHE, 'w'))
    fake = FakeBackend(); cc.be = fake
    with contextlib.redirect_stdout(io.StringIO()): cc.fill('Name', 'Ada')
    check('fill clears before type', fake.ops.index(('key', 'ctrl+a')) < next(i for i, op in enumerate(fake.ops) if op[0] == 'type'), fake.ops)
    check('fill types requested value', ('type', 'Ada') in fake.ops, fake.ops)

    fake = FakeBackend(); cc.be = fake
    result = cc.set_slider(3, x=100, y=200, min_v=0, max_v=10)
    check('slider key path returns exact value', result.get('ok') and result.get('value') == 3, result)
    check('slider uses Home and Right', ('key', 'Home') in fake.ops and sum(op == ('key', 'Right') for op in fake.ops) == 3, fake.ops)

    labeled = {'text': 'E', 'x': 11, 'y': 11, 'w': 12, 'h': 12, 'cx': 17, 'cy': 17, 'conf': 70, 'src': 'icon'}
    junk = {'text': 'e', 'x': 10, 'y': 10, 'w': 10, 'h': 10, 'cx': 15, 'cy': 15, 'conf': 90, 'src': 'ocr'}
    kept = cc.dedup([junk, labeled])
    check('dedup prefers a labeled tiny icon', len(kept) == 1 and kept[0]['src'] == 'icon', kept)
    check('OCR junk and correction helpers', cc._is_ocr_junk('eee') and not cc._is_ocr_junk('Submit') and cc._ocr_correct_label('Eniail') == 'Email')

    accent = os.path.join(tmp, 'accent.png')
    subprocess.run(['convert', '-size', '220x70', 'xc:#5b9fd4', '-fill', '#0a1220', '-gravity', 'center', '-pointsize', '26', '-annotate', '0', 'Submit', accent], check=True)
    check('multi-pass OCR finds accent Submit', 'submit' in ' '.join(mark['text'].lower() for mark in cc.ocr_marks(accent)), cc.ocr_marks(accent))

    iframe = os.path.join(tmp, 'iframe.png')
    subprocess.run(['convert', '-size', '520x160', 'xc:#121820', '-fill', '#0f1419', '-stroke', '#2d3a4f', '-strokewidth', '1', '-draw', 'rectangle 130,40 410,78', iframe], check=True)
    rects = cc._input_border_rects(iframe)
    paired = cc.labeled_input_marks(iframe, [{'text': 'Secret code', 'x': 24, 'y': 50, 'w': 90, 'h': 14, 'cx': 69, 'cy': 57, 'src': 'ocr'}])
    check('bordered iframe entry is detected and paired', bool(rects) and paired and paired[0].get('layout') == 'right', (rects, paired))

    json.dump([
        {'id': 1, 'text': 'Accuracy', 'x': 0, 'y': 0, 'w': 80, 'h': 20, 'cx': 40, 'cy': 10, 'src': 'ocr'},
        {'id': 2, 'text': 'A', 'x': 100, 'y': 50, 'w': 12, 'h': 12, 'cx': 106, 'cy': 56, 'src': 'icon'},
    ], open(cc.MARKS_CACHE, 'w'))
    check('single letter lookup is exact icon', cc.find('A')[0]['src'] == 'icon' and cc.locate('A')['mark']['src'] == 'icon')

    json.dump([{'id': 1, 'text': 'I agree to the terms', 'x': 200, 'y': 400, 'w': 160, 'h': 18, 'cx': 280, 'cy': 409, 'src': 'ocr'}], open(cc.MARKS_CACHE, 'w'))
    agree = cc.locate('agree')
    check('agree resolves to checkbox proxy', agree and agree['via'] == 'agree-checkbox-mark' and agree['cx'] < 280, agree)

    entry = {'id': 2, 'text': 'Secret code', 'role': 'entry', 'input': True, 'layout': 'right', 'x': 130, 'y': 40, 'w': 280, 'h': 38, 'cx': 270, 'cy': 59, 'src': 'icon'}
    json.dump([{'id': 1, 'text': 'Secret code', 'x': 24, 'y': 50, 'w': 90, 'h': 14, 'cx': 69, 'cy': 57, 'src': 'ocr'}, entry], open(cc.MARKS_CACHE, 'w'))
    check('entry mark wins locate', cc.locate('Secret code')['via'] == 'labeled-input-mark')

cc.be, cc.MARKS_CACHE, cc.ensure_input_allowed = saved_be, saved_cache, saved_gate
print('-' * 40)
print(f'{passed} passed, {failed} failed (bakeoff gaps; offline)')
sys.exit(1 if failed else 0)
