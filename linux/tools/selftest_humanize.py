#!/usr/bin/env python3
"""Offline regression checks for guarded opt-in human pointer paths.

No portal, screenshot, keyboard, or pointer operation is performed: all backend
events are captured by a fake object.
"""
import contextlib
import io
import math
import os
import random
import sys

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

print('computerctrl humanize self-test\n' + '-' * 40)
check('Fitts increases with distance', cc.fitts_duration_ms(400, 20, 50, 150) > cc.fitts_duration_ms(20, 20, 50, 150))
check('min jerk endpoints', cc.min_jerk_progress(0) == 0 and cc.min_jerk_progress(1) == 1)
points, duration = cc.human_path(0, 0, 300, 0, target_w=20, rng=random.Random(7))
check('path starts and ends exactly', points[0] == (0, 0) and points[-1] == (300, 0), points)
check('path has positive duration', duration > 0, duration)
os.environ['COMPUTERCTRL_HUMAN_OVERSHOOT'] = '0.12'
os.environ['COMPUTERCTRL_HUMAN_OVERSHOOT_MIN_D'] = '100'
os.environ['COMPUTERCTRL_HUMAN_JITTER'] = '0'
overshoot, _ = cc.human_path(0, 0, 300, 0, target_w=20, rng=random.Random(7))
check('long path overshoots then corrects', max(x for x, _ in overshoot) > 300 and overshoot[-1] == (300, 0))
for key in ('COMPUTERCTRL_HUMAN_OVERSHOOT', 'COMPUTERCTRL_HUMAN_OVERSHOOT_MIN_D', 'COMPUTERCTRL_HUMAN_JITTER'):
    os.environ.pop(key, None)
short, short_ms = cc.human_path(0, 50, 10, 50, target_w=4, rng=random.Random(1))
corridor, _ = cc.human_path(0, 50, 80, 50, target_w=20, rng=random.Random(1))
check('short hop is corridor bounded', max(abs(y - 50) for _, y in corridor) <= 5 and short_ms < 250, (corridor, short_ms))
check('tiny inset stays within hitbox', all(50 <= x < 62 and 50 <= y < 62 for x, y in (cc.click_inset(50, 50, 12, 12, random.Random(n)) for n in range(20))))
check('parser supports human flags', cc.p.parse_args(['tap', 'Save', '--human', '--hover-ms', '120']).hover_ms == 120)

class FakeBackend:
    name = 'x11'
    def __init__(self): self.ops = []
    def move(self, x, y): self.ops.append(('move', int(x), int(y)))
    def click(self, x, y, button='left', double=False): self.ops.append(('click', int(x), int(y), button, double))
    def drag(self, *args): self.ops.append(('drag', args))

saved = cc.be, cc.cursorpos, cc.ensure_input_allowed, cc._HUMANIZE_OVERRIDE, cc._HOVER_MS_OVERRIDE
fake, gates = FakeBackend(), []
cc.be = fake
cc.cursorpos = lambda: {'x': 0, 'y': 0}
cc.ensure_input_allowed = lambda: gates.append('checked')
os.environ.update({
    'COMPUTERCTRL_HUMAN_A': '0', 'COMPUTERCTRL_HUMAN_B': '0',
    'COMPUTERCTRL_HUMAN_HOVER_MIN': '0', 'COMPUTERCTRL_HUMAN_HOVER_MAX': '0',
    'COMPUTERCTRL_HUMAN_JITTER': '0', 'COMPUTERCTRL_HUMAN_OVERSHOOT': '0',
})
cc.set_humanize(True, hover_ms=0)
mark = {'id': 1, 'text': 'Go', 'x': 100, 'y': 100, 'w': 40, 'h': 20, 'cx': 120, 'cy': 110, 'src': 'ocr'}
with contextlib.redirect_stdout(io.StringIO()):
    via = cc.smart_click(mark)
check('human smart click reports human', via == 'human', via)
check('every fake human event went through a gate', len(gates) >= len(fake.ops) >= 2, (len(gates), fake.ops))
clicks = [op for op in fake.ops if op[0] == 'click']
check('human grounded click remains in hitbox', len(clicks) == 1 and 100 <= clicks[0][1] < 140 and 100 <= clicks[0][2] < 120, clicks)
cc.be, cc.cursorpos, cc.ensure_input_allowed, cc._HUMANIZE_OVERRIDE, cc._HOVER_MS_OVERRIDE = saved
for key in list(os.environ):
    if key.startswith('COMPUTERCTRL_HUMAN_'):
        os.environ.pop(key, None)

print('-' * 40)
print(f'{passed} passed, {failed} failed (humanize; offline)')
sys.exit(1 if failed else 0)
