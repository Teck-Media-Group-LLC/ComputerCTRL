#!/usr/bin/env python3
"""computerctrl self-test — regression coverage for the pure grounding logic.
No live display needed: synthesizes fixture images with ImageMagick, runs the
real scan/OCR/locate/icon pipeline against them, and asserts. Run in the sandbox
(needs tesseract + ImageMagick):  python3 tools/selftest.py
"""
import os, sys, subprocess, json, shutil, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('COMPUTERCTRL_BACKEND', 'x11')
import computerctrl as cc

TMP_HANDLE = tempfile.TemporaryDirectory(prefix='cctrl_selftest_')
TMP = TMP_HANDLE.name
def sh(*a): return subprocess.run(a, capture_output=True, text=True)
def convert(*a): return cc.image_convert(*a)
def identify(*a): return cc.image_identify(*a)
PASS = FAIL = SKIP = 0
def check(name, cond, detail=''):
    global PASS, FAIL
    if cond: PASS += 1; print(f'  ok  {name}')
    else:    FAIL += 1; print(f'FAIL  {name}  {detail}')
def skip(name, reason):
    global SKIP
    SKIP += 1; print(f'skip  {name}  ({reason})')

def make_text_img(path, lines):
    # black canvas, white label runs at known positions
    args = ['-size', '600x300', 'xc:black', '-fill', 'white', '-pointsize', '22']
    for txt, x, y in lines:
        args += ['-annotate', f'+{x}+{y}', txt]
    args.append(path); convert(*args)

def make_menubar_img(path):
    # white bar, black text, generous size/spacing so OCR reliably reads all 5
    args = ['-size', '760x70', 'xc:white', '-fill', 'black', '-pointsize', '28']
    for i, w in enumerate(['File', 'Edit', 'View', 'Tools', 'Help']):
        args += ['-annotate', f'+{20 + i*150}+45', w]
    args.append(path); convert(*args)

def make_icons_img(path):
    # gray bar with a row of distinct colored square "icons"
    args = ['-size', '400x80', 'xc:#cccccc']
    for i, col in enumerate(['red', 'green', 'blue', 'orange', 'purple']):
        x = 20 + i*70
        args += ['-fill', col, '-draw', f'roundrectangle {x},20 {x+40},60 5,5']
    args.append(path); convert(*args)

print('computerctrl self-test\n' + '-'*40)

image_tools = bool(cc.imagemagick_command())
ocr_tools = image_tools and bool(shutil.which('tesseract'))

# 1–2. OCR fixtures need the optional Linux/direct-development toolchain.
if ocr_tools:
    img = os.path.join(TMP, 'text.png')
    make_text_img(img, [('Username', 40, 60), ('Password', 40, 140), ('Submit', 400, 220)])
    marks = cc.ocr_marks(img)
    texts = ' '.join(m['text'] for m in marks).lower()
    check('ocr finds Username', 'username' in texts, texts)
    check('ocr finds Submit', 'submit' in texts, texts)
    sub = next((m for m in marks if 'submit' in m['text'].lower()), None)
    check('ocr Submit x is on the right half', sub and sub['cx'] > 300, sub)

    img2 = os.path.join(TMP, 'menu.png')
    make_menubar_img(img2)
    mm = cc.ocr_marks(img2)
    words = [m['text'] for m in mm]
    check('menubar splits into multiple marks', len(mm) >= 3, words)
else:
    for name in ('ocr finds Username', 'ocr finds Submit',
                 'ocr Submit x is on the right half', 'menubar splits into multiple marks'):
        skip(name, 'optional ImageMagick/Tesseract unavailable; macOS uses Apple Vision')

# 3. locate() sub-word interpolation on a merged menu bar mark
cc.MARKS_CACHE = os.path.join(TMP, 'marks.json')
merged = [{'id': 1, 'text': 'File Edit View Tools Help', 'x': 20, 'y': 20,
           'w': 500, 'h': 20, 'cx': 270, 'cy': 30, 'conf': 90, 'src': 'ocr'}]
with open(cc.MARKS_CACHE, 'w') as stream:
    json.dump(merged, stream)
loc = cc.locate('Tools')
check('locate resolves sub-word Tools', loc is not None, loc)
check('locate Tools x is right-of-center (interpolated)', loc and loc['cx'] > 270, loc)
check('locate Tools left-of Help', loc and loc['cx'] < 520, loc)

# 4. dedup precedence a11y > ocr > icon at same point
mixed = [{'cx': 100, 'cy': 100, 'src': 'ocr', 'text': 't'},
         {'cx': 101, 'cy': 101, 'src': 'a11y', 'text': 'a'},
         {'cx': 102, 'cy': 99, 'src': 'icon', 'text': ''}]
d = cc.dedup([dict(m, x=m['cx'], y=m['cy'], w=8, h=8) for m in mixed])
check('dedup collapses coincident marks to 1', len(d) == 1, d)
check('dedup keeps the a11y one', d and d[0]['src'] == 'a11y', d)

# 5–6. Icon proposals and numbered overlays are optional without ImageMagick.
if image_tools:
    img3 = os.path.join(TMP, 'icons.png')
    make_icons_img(img3)
    ic = cc.icon_marks(img3, [])
    check('icon_marks finds several icon regions', len(ic) >= 3, len(ic))
    check('icon marks are icon-sized', all(10 <= m['w'] <= 130 for m in ic), [m['w'] for m in ic])

    img4 = os.path.join(TMP, 'grid.png')
    convert('-size', '300x200', 'xc:navy', img4)
    ok = cc.grid_overlay(img4, os.path.join(TMP, 'grid_out.png'), 50)
    dim = identify('-format', '%wx%h', os.path.join(TMP, 'grid_out.png')).stdout
    check('grid overlay writes same-size image', ok and dim == '300x200', dim)
else:
    skip('icon_marks finds several icon regions', 'optional ImageMagick unavailable')
    skip('icon marks are icon-sized', 'optional ImageMagick unavailable')
    skip('grid overlay writes same-size image', 'optional ImageMagick unavailable')

# 7. timeline merge: trace + HAR align on one epoch-sorted clock
trace_p = os.path.join(TMP, 'trace.jsonl')
with open(trace_p, 'w') as f:
    f.write(json.dumps({'cmd': 'scan', 't': 1000, 'artifact': 'a.png', 'tool': 'computerctrl'}) + '\n')
    f.write(json.dumps({'cmd': 'click', 't': 3000, 'x': 5, 'y': 5, 'tool': 'computerctrl'}) + '\n')
har_p = os.path.join(TMP, 'x.har')
with open(har_p, 'w') as stream:
    json.dump({'log': {'entries': [
        {'startedDateTime': '1970-01-01T00:00:02+00:00', 'time': 10,
         'request': {'method': 'GET', 'url': 'https://x/api'}, 'response': {'status': 200}}]}},
        stream)
tlret = cc.timeline(trace_p, har_p)
kinds = [e['kind'] for e in tlret['events']]
check('timeline merges trace + har', tlret['count'] == 3, tlret['count'])
check('timeline sorts by epoch (scan < GET < click)', kinds == ['scan', 'GET', 'click'], kinds)
check('timeline computes dt from first event', tlret['events'][-1]['dt_ms'] == 2000, tlret['events'][-1]['dt_ms'])

print('-'*40)
print(f'{PASS} passed, {FAIL} failed, {SKIP} skipped (grounding)')

# Hardening suite (paths, redaction, auth fail-closed, portal tokens)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import selftest_hardening as hard
hard_rc = hard.main()
sys.exit(1 if FAIL or hard_rc else 0)
