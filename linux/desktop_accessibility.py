"""Bounded semantic desktop inspection; never guesses Wayland screen positions."""
import time
import hashlib
import re

_focused_target = None


def identity(node):
    """Bind a target to its application process, bus owner and object path."""
    value = f'{node.app.bus_name}|{node.path}|{node.get_process_id()}'
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def target_id(node, path):
    return 'a11y:' + '.'.join(map(str, path)) + '@' + identity(node)


def resolve_target(target):
    api = _api()
    match = re.fullmatch(r'a11y:([0-9]+(?:\.[0-9]+)*)@([a-f0-9]{16})', target)
    if not match:
        raise ValueError('Use a fresh target ID from inspect (including its identity suffix)')
    node = api.Registry.getDesktop(0)
    for index in match.group(1).split('.'):
        node = node.getChildAtIndex(int(index))
        if node is None:
            raise RuntimeError('Target disappeared; inspect again')
    node.clear_cache_single()
    if identity(node) != match.group(2):
        raise RuntimeError('Target identity changed; inspect again before acting')
    return api, node


def active_window():
    return next((w for w in snapshot(windows_only=True)['windows'] if w['active']), None)


def require_focus(window=None, field=None):
    view = snapshot()
    active = next((w for w in view['windows'] if w['active']), None)
    if window and (active is None or active['name'] != window):
        raise RuntimeError('Focus changed: expected window is not active; input was not sent')
    if field and not any(c['focused'] and c['name'] == field for c in view['controls']):
        raise RuntimeError('Focus changed: expected field is not focused; input was not sent')
    return active


def _api():
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi
    import pyatspi
    Atspi.set_timeout(200, 1000)
    return pyatspi


def snapshot(window=None, windows_only=False, include_text=False, limit=250, budget=1.5, exact_window=False):
    api = _api()
    root = api.Registry.getDesktop(0)
    # Persistent clients must consume AT-SPI updates and invalidate cached
    # children/states before observing. Fresh CLI processes did this implicitly.
    from gi.repository import GLib
    context = GLib.MainContext.default()
    until = time.monotonic() + .01
    while context.pending() and time.monotonic() < until:
        context.iteration(False)
    root.clear_cache()
    deadline = time.monotonic() + budget
    windows, controls = [], []
    truncated = False
    visited = 0

    def walk(node, path, depth=0):
        nonlocal truncated, visited
        if node is None or depth > 30:
            return
        if time.monotonic() >= deadline or len(controls) >= limit or visited >= 1500:
            truncated = True
            return
        visited += 1
        try:
            states = node.getState()
            if not states.contains(api.STATE_SHOWING):
                return
            role, name = node.getRoleName(), node.name or ''
            interactive = role in {'text', 'entry', 'password text', 'button', 'push button',
                                  'toggle button', 'check box', 'radio button', 'slider',
                                  'combo box', 'menu item', 'page tab', 'link', 'spin button'}
            if interactive or name:
                control = {'id': target_id(node, path), 'role': role,
                           'name': name[:300], 'enabled': states.contains(api.STATE_ENABLED),
                           'focused': states.contains(api.STATE_FOCUSED)}
                for key, flag in [('checked', api.STATE_CHECKED), ('selected', api.STATE_SELECTED),
                                  ('expanded', api.STATE_EXPANDED)]:
                    control[key] = states.contains(flag)
                try:
                    action = node.queryAction()
                    control['actions'] = [action.getName(i) for i in range(action.nActions)]
                except Exception:
                    control['actions'] = []
                if include_text and role in ('text', 'entry'):
                    try:
                        text = node.queryText()
                        control['value'] = text.getText(0, min(text.characterCount, 2000))
                    except Exception:
                        pass
                controls.append(control)
            for i in range(node.childCount):
                if truncated:
                    break
                walk(node.getChildAtIndex(i), path + [i], depth + 1)
        except Exception:
            pass

    for ai in range(root.childCount):
        if time.monotonic() >= deadline:
            truncated = True
            break
        try:
            app = root.getChildAtIndex(ai)
            for wi in range(app.childCount):
                if time.monotonic() >= deadline:
                    truncated = True
                    break
                frame = app.getChildAtIndex(wi)
                if not frame or frame.getRoleName() not in ('frame', 'window', 'dialog', 'alert'):
                    continue
                states = frame.getState()
                if not (states.contains(api.STATE_SHOWING) or states.contains(api.STATE_ICONIFIED)):
                    continue
                info = {'id': target_id(frame, [ai, wi]), 'name': frame.name or '',
                        'app': app.name or '', 'active': states.contains(api.STATE_ACTIVE),
                        'minimized': states.contains(api.STATE_ICONIFIED),
                        'pid': frame.get_process_id(),
                        'geometryAvailable': False}
                if window and (info['name'] != window if exact_window else window.casefold() not in info['name'].casefold()):
                    continue
                windows.append(info)
                if not windows_only and (window or info['active']):
                    walk(frame, [ai, wi])
        except Exception:
            continue
    active_available = any(w['active'] for w in windows)
    usable_controls = any(c.get('actions') or c['role'] in ('entry','text','password text') for c in controls)
    hint = None
    if not active_available:
        hint = 'No active accessible window. Check accessibility status; Chrome may need reopening with --force-renderer-accessibility.'
    elif not windows_only and not usable_controls:
        hint = 'Window found but no interactive controls are exposed. Use screenshots; Chrome may need --force-renderer-accessibility at launch.'
    return {'windows': windows, 'controls': controls, 'truncated': truncated,
            'activeWindowAvailable': active_available, 'semanticControlsAvailable': usable_controls if not windows_only else None,
            'observationHint': hint,
            'coordinates': 'Use screenshot pixels; accessibility positions are not trusted on Wayland.'}


def interact(target, name, role, action, before_action=lambda: None):
    api, node = resolve_target(target)
    if (node.name or '')[:300] != name or node.getRoleName() != role:
        raise RuntimeError('Target changed; inspect again before acting')
    states = node.getState()
    if not (states.contains(api.STATE_SHOWING) and states.contains(api.STATE_ENABLED)):
        raise RuntimeError('Target is hidden or disabled')
    ancestor = node
    for _ in range(64):
        if ancestor is None: break
        if ancestor.getRoleName() in ('frame', 'window', 'dialog'):
            ancestor.clear_cache_single()
            if not ancestor.getState().contains(api.STATE_ACTIVE):
                raise RuntimeError('Target window is not active; focus it before acting')
            break
        ancestor = ancestor.parent
    before_checked = states.contains(api.STATE_CHECKED)
    if action == 'focus':
        before_action()
        ok = node.queryComponent().grabFocus()
    else:
        actions = node.queryAction()
        index = next((i for i in range(actions.nActions) if actions.getName(i) == action), None)
        if index is None:
            raise ValueError('Action not supported by this target; inspect again')
        before_action()
        ok = actions.doAction(index)
    if not ok:
        raise RuntimeError('Application refused the action')
    expected_state = api.STATE_FOCUSED if action == 'focus' else api.STATE_CHECKED if role in ('check box', 'toggle button') else None
    verified = False
    if expected_state is not None:
        deadline = time.monotonic() + .75
        while True:
            node.clear_cache_single()
            observed = node.getState().contains(expected_state)
            verified = observed if action == 'focus' else observed != before_checked
            if verified or time.monotonic() >= deadline:
                break
            time.sleep(.02)
        if not verified:
            raise RuntimeError('Action sent but expected control state was not confirmed; do not retry blindly')
    return {'ok': True, 'id': target, 'action': action, 'via': 'accessibility',
            'deliveryVerified': verified}


def focused_text():
    """Private verification state; password controls are never read."""
    global _focused_target
    if _focused_target:
        try:
            return read_text_target(_focused_target)
        except Exception:
            _focused_target = None
    try:
        for control in snapshot()['controls']:
            if control['focused'] and control['role'] in ('text', 'entry'):
                result = read_text_target(control)
                _focused_target = {k:control[k] for k in ('id','name','role')}
                return result
    except Exception:
        pass
    return None


def read_text_target(target):
    api, node = resolve_target(target['id'])
    if ((node.name or '')[:300] != target['name'] or node.getRoleName() != target['role']
            or target['role'] not in ('text', 'entry')
            or not node.getState().contains(api.STATE_FOCUSED)):
        raise RuntimeError('Focused text target changed')
    ancestor = node.parent
    active = False
    for _ in range(64):
        if ancestor is None: break
        if ancestor.getRoleName() in ('frame', 'window', 'dialog'):
            ancestor.clear_cache_single()
            active = ancestor.getState().contains(api.STATE_ACTIVE)
            break
        ancestor = ancestor.parent
    if not active:
        raise RuntimeError('Focused field window is no longer active')
    text = node.queryText()
    if text.characterCount > 65536:
        raise RuntimeError('Focused text exceeds verification limit')
    result = {**target, 'value': text.getText(0, text.characterCount)}
    try:
        result['caret'] = text.caretOffset
        result['selections'] = [list(text.getSelection(i)) for i in range(min(2, text.getNSelections()))]
        # Some bridges expose UTF-16 offsets while Python strings count Unicode
        # code points. Convert through the bridge instead of slicing an emoji.
        if text.characterCount != len(result['value']):
            def offset(value):
                return len(text.getText(0,value)) if 0 <= value <= text.characterCount else -1
            result['caret'] = offset(result['caret'])
            result['selections'] = [[offset(start),offset(end)] for start,end in result['selections']]
    except Exception:
        pass
    return result


def wait_text(text, window, timeout=5):
    """Wait for a scoped semantic outcome; observes repeatedly, never repeats input."""
    if not text:
        raise ValueError('Expected outcome text cannot be empty')
    deadline = time.monotonic() + timeout
    bound_identity = None
    while True:
        view = snapshot(window=window, include_text=True, exact_window=True)
        exact = [entry for entry in view['windows'] if entry['name'] == window]
        if len(exact) > 1:
            raise RuntimeError('Outcome window is ambiguous')
        if exact:
            identity_value = exact[0]['id'].rsplit('@',1)[-1]
            if bound_identity is not None and identity_value != bound_identity:
                raise RuntimeError('Outcome window was replaced while waiting')
            bound_identity = identity_value
            # snapshot's window filter is substring-based; do not accept a
            # match from another similarly named window in the same result.
            if len(view['windows']) == 1:
                for control in view['controls']:
                    if text in control['name'] or text in control.get('value',''):
                        return {'matched': True, 'via': 'accessibility', 'window': window,
                                'target': control['id'], 'role': control['role']}
        if time.monotonic() >= deadline:
            raise RuntimeError('Expected application outcome was not observed before timeout; no action was repeated')
        time.sleep(.03)
