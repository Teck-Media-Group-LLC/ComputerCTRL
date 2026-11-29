#!/usr/bin/env python3
"""Read-only native macOS smoke tests for ComputerCTRL.

No input is posted and no permission dialog is requested. Run after granting
Screen Recording and Accessibility:

    python3 tools/macos-selftest.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('COMPUTERCTRL_BACKEND', 'macos')

import computerctrl as cc
import macos_native as native


def check(name, condition, detail=''):
    if not condition:
        raise AssertionError(f'{name}: {detail}')
    print(f'ok  {name}')


def main() -> int:
    check('backend auto/native', cc.BACKEND == 'macos', cc.BACKEND)
    permissions = native.permission_status()
    check('permission fields', all(
        key in permissions for key in ('screenCapture', 'accessibility', 'postEvent', 'listenEvent')
    ), permissions)
    check('screen capture permission', permissions['screenCapture'], permissions)
    check('accessibility permission', permissions['accessibility'], permissions)
    check('post-event permission', permissions['postEvent'], permissions)
    check('input-monitoring permission', permissions['listenEvent'], permissions)

    width, height = native.display_size()
    check('display size', width > 0 and height > 0, (width, height))

    windows = native.windows()
    check('window list shape', isinstance(windows, list), type(windows))
    if windows:
        check('window geometry', all(
            key in windows[0] for key in ('id', 'pid', 'owner', 'name', 'x', 'y', 'w', 'h')
        ), windows[0])

    with tempfile.TemporaryDirectory(prefix='computerctrl-macos-') as temp:
        full = os.path.join(temp, 'full.png')
        region = os.path.join(temp, 'region.png')
        check('native screenshot', cc.be.screenshot(full), full)
        check('screenshot dimensions', cc.image_dimensions(full) == (width, height), cc.image_dimensions(full))
        check('native region screenshot', cc.be.screenshot_region(region, '20,30,100,80'), region)
        check('region dimensions', cc.image_dimensions(region) == (100, 80), cc.image_dimensions(region))

    marks = native.accessibility_marks(width, height, host_rects_out=[])
    check('AX grounding shape', isinstance(marks, list), type(marks))
    if marks:
        check('AX mark shape', all(
            key in marks[0] for key in ('text', 'role', 'x', 'y', 'w', 'h', 'cx', 'cy', 'apath')
        ), marks[0])

    print(json.dumps({
        'permissions': permissions,
        'display': [width, height],
        'windows': len(windows),
        'accessibilityMarks': len(marks),
    }))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
