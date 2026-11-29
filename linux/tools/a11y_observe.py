#!/usr/bin/env python3
# The desktop's "scan": walk the AT-SPI accessibility tree and return
# actionable widgets with their names, roles, and CENTER coordinates — so an
# agent clicks "Pencil" by name instead of guessing pixels. The desktop analog
# of BrowserCTRL's get_page_elements.
import sys, json
import pyatspi

ACTIONABLE = {'push button','toggle button','menu item','check menu item','radio menu item',
              'check box','radio button','text','entry','password text','slider','spin button',
              'page tab','list item','menu','combo box','link','icon','tree item'}

def extents(acc):
    try:
        e = acc.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        return e.x, e.y, e.width, e.height
    except Exception:
        return -1,-1,0,0

def walk(acc, out, depth=0):
    if depth > 40 or acc is None: return
    try:
        role = acc.getRoleName(); name = (acc.name or '').strip()
        states = acc.getState()
        showing = states.contains(pyatspi.STATE_SHOWING) and states.contains(pyatspi.STATE_VISIBLE)
        if role in ACTIONABLE and name and showing:
            x,y,w,h = extents(acc)
            if w > 0 and h > 0:
                out.append({'name': name[:60], 'role': role,
                            'x': x + w//2, 'y': y + h//2, 'w': w, 'h': h,
                            'enabled': states.contains(pyatspi.STATE_ENABLED)})
    except Exception:
        pass
    try:
        for i in range(acc.childCount):
            walk(acc.getChildAtIndex(i), out, depth+1)
    except Exception:
        pass

target = sys.argv[1] if len(sys.argv) > 1 else None
desktop = pyatspi.Registry.getDesktop(0)
apps = []
for i in range(desktop.childCount):
    try:
        app = desktop.getChildAtIndex(i)
        if app is None: continue
        if target and target.lower() not in (app.name or '').lower(): continue
        out = []; walk(app, out)
        if out: apps.append({'app': app.name, 'count': len(out), 'widgets': out})
    except Exception:
        pass
print(json.dumps(apps, indent=1))
