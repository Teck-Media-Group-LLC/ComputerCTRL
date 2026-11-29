"""Verified GNOME window selection via the normal overview accessibility tree.

No Shell Eval, unsafe mode, private window-focus interface or coordinate guesses.
"""
import time
import desktop_accessibility as accessibility


def overview(value=None):
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    if value is not None:
        bus.call_sync('org.gnome.Shell', '/org/gnome/Shell',
                      'org.freedesktop.DBus.Properties', 'Set',
                      GLib.Variant('(ssv)', ('org.gnome.Shell', 'OverviewActive',
                                           GLib.Variant('b', value))),
                      None, Gio.DBusCallFlags.NONE, 2000, None)
    result = bus.call_sync('org.gnome.Shell', '/org/gnome/Shell',
                          'org.freedesktop.DBus.Properties', 'Get',
                          GLib.Variant('(ss)', ('org.gnome.Shell', 'OverviewActive')),
                          None, Gio.DBusCallFlags.NONE, 2000, None)
    return bool(result.unpack()[0])


def choose_window(query, windows):
    candidates = [w for w in windows if w['name'] == query or w['id'] == query]
    if not candidates and not query.startswith('a11y:'):
        candidates = [w for w in windows if query.casefold() in w['name'].casefold()]
    if len(candidates) != 1:
        raise RuntimeError('Window not found or title is ambiguous; use windows to choose a unique title/ID')
    return candidates[0]


def _preview(title, budget=1.0):
    api = accessibility._api()
    from gi.repository import GLib
    context = GLib.MainContext.default()
    until = time.monotonic() + .02
    while context.pending() and time.monotonic() < until:
        context.iteration(False)
    root = api.Registry.getDesktop(0)
    root.clear_cache()
    app = next((app for app in root if app and app.name == 'gnome-shell'), None)
    if app is None:
        return None  # Opening the overview can briefly rebuild the shell tree.
    deadline = time.monotonic() + budget
    stack = [(app, None)]
    candidates = {}
    visited = 0
    while stack:
        if time.monotonic() >= deadline or visited >= 3000:
            return None  # Retry observation within the outer deadline, never a partial match.
        node, button = stack.pop()
        if node is None:
            continue
        visited += 1
        try:
            role = node.getRoleName()
            state = node.getState()
            if role in ('button', 'push button'):
                if not state.contains(api.STATE_SHOWING):
                    continue
                button = node if state.contains(api.STATE_ENABLED) else None
            elif role != 'application' and button is None and not state.contains(api.STATE_SHOWING):
                continue
            # Captions can be hidden until hover/focus; their owning preview is
            # still showing. Reading the caption doesn't imply clicking it.
            if role == 'label' and node.name == title and button is not None:
                candidates[accessibility.identity(button)] = button
            for index in range(node.childCount):
                stack.append((node.getChildAtIndex(index), button))
        except Exception:
            continue
    if len(candidates) > 1:
        raise RuntimeError('More than one overview preview matches; no window activated')
    return next(iter(candidates.values()), None)


def focus_window(query, send_key, timeout=4, before_action=lambda: None):
    view = accessibility.snapshot(windows_only=True)
    if view['truncated']:
        raise RuntimeError('Window inventory is incomplete; no window activated')
    target = choose_window(query, view['windows'])
    if target['active']:
        return {'verified': True, 'via': 'already-active', 'window': target}
    was_open = overview()
    try:
        before_action()
        overview(True)
        deadline = time.monotonic() + timeout
        preview = None
        while time.monotonic() < deadline:
            preview = _preview(target['name'])
            if preview is not None:
                break
            time.sleep(.05)
        if preview is None:
            raise RuntimeError('Requested window has no selectable overview preview')
        before_action()
        if not preview.queryComponent().grabFocus():
            raise RuntimeError('GNOME refused to focus the window preview')
        preview.clear_cache_single()
        api = accessibility._api()
        if not overview() or not preview.getState().contains(api.STATE_FOCUSED):
            raise RuntimeError('Overview focus changed; no activation key sent')
        send_key('Return')
        expected_identity = target['id'].rsplit('@', 1)[-1]
        while time.monotonic() < deadline:
            active = accessibility.active_window()
            if active and active['id'].rsplit('@', 1)[-1] == expected_identity:
                return {'verified': True, 'via': 'gnome-overview-accessibility', 'window': active}
            time.sleep(.05)
        raise RuntimeError('Activation was sent but the requested window did not become active; do not retry blindly')
    finally:
        if not was_open:
            overview(False)
