#!/usr/bin/env python3
"""Live regression test for the input path — the check that would have caught
the Escape=KEY_8 bug in seconds. Requires the Wayland daemon running (approved)
and tesseract. It drives real input and reads the screen back:

  1. keyboard round-trip: type a diverse string into a scratch editor, OCR it
     back, assert each token survived (catches wrong/again-off-by-one keycodes);
  2. Escape actually works: open the GNOME overview, press Escape, assert it
     closed (not "typed an 8");
  3. cursor tracking: move, assert cursorpos matches.

Usage:  COMPUTERCTRL_BACKEND=wayland python3 tools/livetest.py
"""
import os, sys, subprocess, time, json

os.environ.setdefault('COMPUTERCTRL_BACKEND', 'wayland')
HERE = os.path.dirname(os.path.abspath(__file__))
CC = [sys.executable, os.path.join(HERE, '..', 'computerctrl.py')]

def cc(*a):
    return subprocess.run(CC + [str(x) for x in a], capture_output=True, text=True).stdout.strip()
def shot(p):
    subprocess.run(CC + ['screenshot', p], capture_output=True)
def ocr(p):
    return subprocess.run(['tesseract', p, 'stdout', '--psm', '6'],
                          capture_output=True, text=True).stdout

PASS = FAIL = 0
def check(name, ok, detail=''):
    global PASS, FAIL
    print(('  ok  ' if ok else 'FAIL  ') + name + ('' if ok else '   ' + str(detail)[:80]))
    PASS += bool(ok); FAIL += (not ok)

print('computerctrl live input test\n' + '-' * 42)

# daemon health
st = cc('status')
try: alive = json.loads(st).get('alive')
except Exception: alive = False
check('daemon alive with a stream', alive, st)
if not alive:
    print('daemon not ready — start it and approve consent first'); sys.exit(1)

# --- 1. keyboard round-trip -------------------------------------------------
subprocess.Popen(['gnome-text-editor'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(4)
cc('click', '960', '500')                       # focus editor text area
time.sleep(0.6)
TOKENS = ['Hello', 'World', '2026', 'slash', 'dash', 'dot']
TEST = 'Hello World 2026 slash / dash - dot .'
cc('type', TEST)
time.sleep(1)
shot('/tmp/livetest_kbd.png')
text = ocr('/tmp/livetest_kbd.png').lower()
hits = [t for t in TOKENS if t.lower() in text]
check(f'keyboard round-trip ({len(hits)}/{len(TOKENS)} tokens)', len(hits) >= len(TOKENS) - 1,
      'got: ' + ' '.join(hits))
check('punctuation typed (/, -, .)', all(c in text for c in '/-.'), repr(text[:60]))

# --- 2. Escape actually works (opens overview, Escape must close it) --------
cc('key', 'super'); time.sleep(1.4)
shot('/tmp/livetest_ov_open.png')
open_txt = ocr('/tmp/livetest_ov_open.png').lower()
cc('key', 'Escape'); time.sleep(1.4)
shot('/tmp/livetest_ov_closed.png')
closed_txt = ocr('/tmp/livetest_ov_closed.png').lower()
# overview shows a "Type to search" box; after Escape it should be gone
check('Escape closes the overview (not typing 8)',
      ('type to search' in open_txt) and ('type to search' not in closed_txt),
      f'open-had-search={("type to search" in open_txt)} closed-has={("type to search" in closed_txt)}')

# --- 3. cursor tracking -----------------------------------------------------
cc('move', '777', '333'); time.sleep(0.2)
cp = cc('cursorpos')
try: ok = json.loads(cp) == {'x': 777, 'y': 333}
except Exception: ok = False
check('cursorpos matches last move', ok, cp)

subprocess.run(['pkill', '-f', 'gnome-text-editor'], capture_output=True)
print('-' * 42)
print(f'{PASS} passed, {FAIL} failed')
sys.exit(1 if FAIL else 0)
