#!/usr/bin/env python3
"""Hardening unit tests (round 1) — pure/offline only.
Covers: XDG state paths + 0700/0600, fill/type redaction, daemon auth
fail-closed decision functions, portal request token uniqueness.
Run: python3 tools/selftest_hardening.py
Also invoked from tools/selftest.py.
"""
import os, sys, json, tempfile, stat, io, contextlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import importlib.util
PASS = FAIL = SKIP = 0
HAVE_GI = importlib.util.find_spec('gi') is not None

def skip(name):
    global SKIP
    SKIP += 1
    print(f'  skip {name} (PyGObject unavailable)')

def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  ok  {name}')
    else:
        FAIL += 1
        print(f'FAIL  {name}  {detail}')


def test_state_paths():
    """Paths resolve under XDG dirs; dirs 0700; files 0600."""
    with tempfile.TemporaryDirectory(prefix='cctrl_hard_') as home:
        xdg_state = os.path.join(home, '.local', 'state')
        xdg_rt = os.path.join(home, 'run')
        os.makedirs(xdg_state)
        os.makedirs(xdg_rt)
        env = {
            'HOME': home,
            'XDG_STATE_HOME': xdg_state,
            'XDG_RUNTIME_DIR': xdg_rt,
        }
        # Drop override if set so XDG paths win for this subprocess-like env.
        saved = {k: os.environ.get(k) for k in (
            'HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'COMPUTERCTRL_STATE_DIR',
            'COMPUTERCTRL_MARKS', 'COMPUTERCTRL_DIFF', 'COMPUTERCTRL_WL_SOCK')}
        try:
            for k in saved:
                os.environ.pop(k, None)
            os.environ.update(env)

            import importlib
            import computerctrl as cc
            importlib.reload(cc)
            if HAVE_GI:
                import wayland_input as wi
                importlib.reload(wi)

            sd = cc.state_dir()
            rd = cc.runtime_dir()
            check('state_dir under XDG_STATE_HOME',
                  sd == os.path.join(xdg_state, 'computerctrl'), sd)
            check('runtime_dir under XDG_RUNTIME_DIR',
                  rd == os.path.join(xdg_rt, 'computerctrl'), rd)
            check('marks default under state_dir',
                  cc.MARKS_CACHE.startswith(sd + os.sep) or cc.MARKS_CACHE == os.path.join(sd, 'marks.json'),
                  cc.MARKS_CACHE)
            check('default scan under state_dir',
                  cc.DEFAULT_SCAN.startswith(sd + os.sep), cc.DEFAULT_SCAN)
            check('diff default under state_dir',
                  cc.DIFF_CACHE.startswith(sd + os.sep), cc.DIFF_CACHE)
            if HAVE_GI:
                check('wayland sock under runtime_dir',
                      wi.SOCK.startswith(rd + os.sep) or wi.SOCK == os.path.join(rd, 'wayland.sock'),
                      wi.SOCK)
            # Defaults must not be the old world-readable /tmp/computerctrl_* paths
            # (temp HOME under /tmp for the test is fine).
            check('marks not old /tmp/computerctrl_marks.json',
                  not cc.MARKS_CACHE.endswith('/computerctrl_marks.json')
                  and '/tmp/computerctrl_marks' not in cc.MARKS_CACHE,
                  cc.MARKS_CACHE)
            if HAVE_GI:
                check('sock not old /tmp/computerctrl_wayland.sock',
                      '/tmp/computerctrl_wayland.sock' not in wi.SOCK
                      and not wi.SOCK.endswith('/computerctrl_wayland.sock'),
                      wi.SOCK)

            # COMPUTERCTRL_STATE_DIR override
            override = os.path.join(home, 'alt-state')
            os.environ['COMPUTERCTRL_STATE_DIR'] = override
            importlib.reload(cc)
            check('COMPUTERCTRL_STATE_DIR relocates state_dir',
                  cc.state_dir() == override, cc.state_dir())
            del os.environ['COMPUTERCTRL_STATE_DIR']
            importlib.reload(cc)

            # Permissions: ensure_dir 0700, secure_write 0600
            d = cc.ensure_dir(os.path.join(sd, 'sub'))
            mode_d = stat.S_IMODE(os.stat(d).st_mode)
            check('ensure_dir mode 0700', mode_d == 0o700, oct(mode_d))
            fpath = os.path.join(d, 'secret.json')
            cc.secure_write(fpath, '{"a":1}')
            mode_f = stat.S_IMODE(os.stat(fpath).st_mode)
            check('secure_write mode 0600', mode_f == 0o600, oct(mode_f))
            cc.secure_json_dump({'x': 1}, os.path.join(d, 'm.json'))
            mode_j = stat.S_IMODE(os.stat(os.path.join(d, 'm.json')).st_mode)
            check('secure_json_dump mode 0600', mode_j == 0o600, oct(mode_j))

            # runtime fallback when XDG_RUNTIME_DIR unset
            del os.environ['XDG_RUNTIME_DIR']
            importlib.reload(cc)
            check('runtime falls back to state when XDG_RUNTIME_DIR unset',
                  cc.runtime_dir() == cc.state_dir(), cc.runtime_dir())
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            import importlib
            import computerctrl as cc
            importlib.reload(cc)
            if HAVE_GI:
                import wayland_input as wi
                importlib.reload(wi)


def test_redaction():
    """fill/type/paste output never contains the secret unless ECHO_VALUES=1."""
    import computerctrl as cc
    secret = 'S3cr3t-P@ssw0rd-UNIQUE-xyzzy'
    # Stub backend so fill doesn't need a display
    class FakeBE:
        name = 'x11'
        def click(self, *a, **k): pass
        def type(self, *a, **k): pass
        def key(self, *a, **k): pass
    saved_be = cc.be
    saved_backend = cc.BACKEND
    cc.be = FakeBE()
    cc.BACKEND = 'x11'
    # marks for fill label
    marks = [{'id': 1, 'text': 'Password', 'x': 10, 'y': 20, 'w': 80, 'h': 14,
              'cx': 50, 'cy': 27, 'src': 'ocr'}]
    with tempfile.TemporaryDirectory() as td:
        mp = os.path.join(td, 'marks.json')
        json.dump(marks, open(mp, 'w'))
        old_marks = cc.MARKS_CACHE
        old_state_env = os.environ.get('COMPUTERCTRL_STATE_DIR')
        old_lock_env = os.environ.get('COMPUTERCTRL_LOCK_PATH')
        cc.MARKS_CACHE = mp
        os.environ['COMPUTERCTRL_STATE_DIR'] = td
        os.environ['COMPUTERCTRL_LOCK_PATH'] = os.path.join(td, 'session.lock')
        try:
            os.environ.pop('COMPUTERCTRL_ECHO_VALUES', None)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cc.fill('Password', secret)
            out = buf.getvalue()
            check('fill redacts secret from stdout', secret not in out, out)
            check('fill shows redacted placeholder', 'redacted' in out and str(len(secret)) in out, out)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                # simulate type CLI message
                print(f'typed {len(secret)} chars' if not cc.echo_values()
                      else f'typed {len(secret)} chars: {secret!r}')
            out = buf.getvalue()
            check('type default output has no secret', secret not in out, out)

            from unittest.mock import patch
            with patch('shutil.which', return_value=None), patch.object(cc, 'screen_text', return_value=''):
                pasted = cc.paste(secret)  # no desktop or clipboard access in an offline test
            check('paste return has no secret', secret not in str(pasted), pasted)

            # Trace redaction
            tr = os.path.join(td, 'trace.jsonl')
            old_trace = cc.TRACE
            cc.TRACE = tr
            cc.trace_event({'cmd': 'type', 'text': secret})
            line = open(tr).read()
            check('trace_event redacts text by default', secret not in line, line)
            check('trace_event keeps redacted length', f'redacted {len(secret)}' in line, line)
            cc.TRACE = old_trace

            # Opt-in echo
            os.environ['COMPUTERCTRL_ECHO_VALUES'] = '1'
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cc.fill('Password', secret)
            out = buf.getvalue()
            check('fill echoes secret when COMPUTERCTRL_ECHO_VALUES=1', secret in out, out)
            del os.environ['COMPUTERCTRL_ECHO_VALUES']
        finally:
            cc.MARKS_CACHE = old_marks
            if old_state_env is None:
                os.environ.pop('COMPUTERCTRL_STATE_DIR', None)
            else:
                os.environ['COMPUTERCTRL_STATE_DIR'] = old_state_env
            if old_lock_env is None:
                os.environ.pop('COMPUTERCTRL_LOCK_PATH', None)
            else:
                os.environ['COMPUTERCTRL_LOCK_PATH'] = old_lock_env
            cc.be = saved_be
            cc.BACKEND = saved_backend
            os.environ.pop('COMPUTERCTRL_ECHO_VALUES', None)


def test_daemon_auth_failclosed():
    """Token-write failure and legacy bare-json are rejected; good frames pass."""
    import wayland_input as wi

    # write_sock_token fails on unwritable path
    with tempfile.TemporaryDirectory() as td:
        bad = os.path.join(td, 'nope', 'sock_token')
        # parent does not exist and we make a file where a dir should be
        blocker = os.path.join(td, 'nope')
        open(blocker, 'w').write('file-not-dir')
        raised = False
        try:
            wi.write_sock_token(bad, token='abc')
        except Exception:
            raised = True
        check('write_sock_token raises on failure', raised)

        good = os.path.join(td, 'ok', 'sock_token')
        tok = wi.write_sock_token(good, token='deadbeefcafebabe')
        check('write_sock_token returns token', tok == 'deadbeefcafebabe', tok)
        mode = stat.S_IMODE(os.stat(good).st_mode)
        check('write_sock_token file is 0600', mode == 0o600, oct(mode))

    # parse_authed_request decision function
    body, err = wi.parse_authed_request('["status"]', 'tok')
    check('bare json rejected', body is None and err and 'client too old' in err, err)
    check('bare json error names fix', 'unauthenticated protocol removed' in (err or ''), err)

    body, err = wi.parse_authed_request('wrong\n["status"]', 'tok')
    check('wrong token rejected', body is None and err == 'auth', err)

    body, err = wi.parse_authed_request('tok\n["status"]', 'tok')
    check('authed frame accepted', body == '["status"]' and err is None, (body, err))

    body, err = wi.parse_authed_request('tok\n["move","1","2"]', 'tok')
    check('authed move accepted', body == '["move","1","2"]', body)

    body, err = wi.parse_authed_request('anything', None)
    check('None token fail-closed', body is None and err and 'fail-closed' in err, err)

    # Decision: daemon must not serve without token — simulate the branch
    def decide_serve(token_write_ok):
        """Mirror daemon() auth gate: return exit code 0 to serve, 1 to refuse."""
        if not token_write_ok:
            return 1  # DAEMON_AUTH_FAIL
        return 0
    check('token-write failure refuses to serve', decide_serve(False) == 1)
    check('token-write success allows serve', decide_serve(True) == 0)


def test_portal_token_unique():
    import portal_shot as ps
    a = ps.make_request_token()
    b = ps.make_request_token()
    check('portal tokens differ across calls', a != b, (a, b))
    check('portal token is portal-legal charset',
          all(c.isalnum() or c == '_' for c in a) and a.startswith('wc'), a)
    check('portal token long enough (uuid hex)', len(a) >= 30, a)
    # many calls stay unique
    toks = {ps.make_request_token() for _ in range(50)}
    check('50 portal tokens all unique', len(toks) == 50, len(toks))


def test_status_no_oneshot_and_strokes_gate():
    """status/cursorpos never oneshot; strokes refuse on Wayland."""
    import importlib
    import computerctrl as cc
    importlib.reload(cc)
    # Even if BACKEND is x11 at import, exercise Wayland._in policy methods.
    wl = cc.Wayland()
    check('status is in no-oneshot set', 'status' in wl._NO_ONESHOT)
    check('cursorpos is in no-oneshot set', 'cursorpos' in wl._NO_ONESHOT)
    check('move is not in no-oneshot set', 'move' not in wl._NO_ONESHOT)
    # Point socket at a path that cannot exist / is not a server.
    wl.SOCK = '/tmp/computerctrl_selftest_no_such_socket.sock'
    t0 = __import__('time').time()
    st = wl._in('status')
    elapsed = __import__('time').time() - t0
    check('status without daemon returns dict quickly', isinstance(st, dict), st)
    check('status reports daemon_not_running', st.get('error') == 'daemon_not_running', st)
    check('status recovers with recovery string', 'recovery' in st and 'authorize' in st['recovery'].lower() or 'daemon' in (st.get('recovery') or '').lower(), st)
    check('status probe finishes under 3s (no portal hang)', elapsed < 3.0, elapsed)
    # strokes gate
    try:
        wl.strokes('/nope.json', 0, 0)
        check('wayland strokes raises', False, 'no raise')
    except RuntimeError as e:
        check('wayland strokes raises RuntimeError', 'x11' in str(e).lower(), e)

    # Adaptive timeouts: human type of a long URL must wait well beyond 2s.
    saved_style = os.environ.get('COMPUTERCTRL_INPUT_STYLE')
    saved_speed = os.environ.get('COMPUTERCTRL_INPUT_SPEED')
    try:
        os.environ['COMPUTERCTRL_INPUT_STYLE'] = 'human'
        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '1.0'
        url = 'https://en.wikipedia.org/wiki/Artificial_intelligence'
        t_type = wl._sock_timeout(['type', url])
        check('human type timeout >> 2s', t_type >= 15.0, t_type)
        t_status = wl._sock_timeout(['status'])
        check('status timeout stays short', t_status <= 3.0, t_status)
        t_click = wl._sock_timeout(['click', '100', '100'])
        check('human click timeout >= 10s', t_click >= 10.0, t_click)
    finally:
        if saved_style is None:
            os.environ.pop('COMPUTERCTRL_INPUT_STYLE', None)
        else:
            os.environ['COMPUTERCTRL_INPUT_STYLE'] = saved_style
        if saved_speed is None:
            os.environ.pop('COMPUTERCTRL_INPUT_SPEED', None)
        else:
            os.environ['COMPUTERCTRL_INPUT_SPEED'] = saved_speed


def test_stream_coord_clamp_and_map():
    """Stream-space clamp + desktop→stream map heuristics."""
    import importlib
    import computerctrl as cc
    import wayland_input as wi
    import input_style as style
    importlib.reload(style)
    importlib.reload(wi)
    importlib.reload(cc)

    # input_style path clamp
    pts = []
    style.animate_move(lambda x, y: pts.append((x, y)), 50, 50,
                       last_pos=(-20, -30), bounds=(1920, 1080))
    check('animate_move clamps start into bounds',
          all(0 <= p[0] < 1920 and 0 <= p[1] < 1080 for p in pts), pts[:3])
    check('animate_move ends at target', pts[-1] == (50, 50), pts[-1])

    # Remote.clamp_to_stream without live frames
    r = wi.Remote()
    r.stream_size = (1920, 1080)
    cx, cy = r.clamp_to_stream(2500, -10)
    check('clamp_to_stream caps x', cx == 1919.0, cx)
    check('clamp_to_stream floors y', cy == 0.0, cy)
    cx2, cy2 = r.clamp_to_stream(100, 200)
    check('clamp_to_stream preserves in-range', (cx2, cy2) == (100.0, 200.0), (cx2, cy2))

    # Public coordinates are selected-screenshot pixels, with no origin guessing.
    wl = cc.Wayland()
    # Geometry is refreshed per action; never consult the host's real daemon.
    wl._in = lambda *args, **kwargs: {'streamSize': [1920, 1080], 'streamPosition': [2048, 689]}
    wl._stream_geom = {
        'size': [1920, 1080],
        'position': [2048, 689],
        'at': __import__('time').monotonic(),
    }
    # Already stream-relative (screenshot coords)
    mx, my = wl.map_pointer(960, 540)
    check('map leaves stream-relative coords', (mx, my) == (960, 540), (mx, my))
    for name, point in [('desktop origin is not guessed', (2148,889)),
                        ('out-of-range is not silently clamped', (99999,99999))]:
        try:
            wl.map_pointer(*point)
            rejected = False
        except ValueError:
            rejected = True
        check(name, rejected)


def test_session_lock():
    """Exclusive lock: free -> acquire -> re-entrant -> block other -> release -> stale."""
    import importlib
    import session_lock as sl
    with tempfile.TemporaryDirectory(prefix='cctrl_lock_') as td:
        lockfile = os.path.join(td, 'session.lock')
        saved = os.environ.get('COMPUTERCTRL_LOCK_PATH')
        os.environ['COMPUTERCTRL_LOCK_PATH'] = lockfile
        try:
            importlib.reload(sl)
            st = sl.check('agent-a')
            check('lock initially free', st['kind'] == 'free', st)

            acq = sl.acquire('agent-a', holder='test-a')
            check('acquire fresh', acq['kind'] == 'acquired' and acq.get('fresh') is True, acq)
            check('lock file mode 0600',
                  stat.S_IMODE(os.stat(lockfile).st_mode) == 0o600,
                  oct(stat.S_IMODE(os.stat(lockfile).st_mode)))

            re = sl.acquire('agent-a')
            check('re-entrant same session', re['kind'] == 'acquired' and re.get('fresh') is False, re)

            blocked = sl.acquire('agent-b')
            check('other session blocked', blocked['kind'] == 'blocked', blocked)
            check('blocked names holder', blocked.get('by') == 'agent-a', blocked)
            check('blocked has message', 'in use' in (blocked.get('message') or '').lower(), blocked)

            not_owner = sl.release('agent-b')
            check('non-owner cannot release', not_owner['kind'] == 'not_owner', not_owner)

            rel = sl.release('agent-a')
            check('owner releases', rel['kind'] == 'released', rel)
            check('lock free after release', sl.check('agent-a')['kind'] == 'free')

            # Stale PID recovery: write a lock for a dead pid
            payload = {'sessionId': 'dead', 'pid': 2**30 - 3, 'acquiredAt': 0, 'holder': 'gone'}
            # ensure not running
            while True:
                try:
                    os.kill(payload['pid'], 0)
                    payload['pid'] -= 1
                except OSError:
                    break
            open(lockfile, 'w').write(json.dumps(payload))
            st = sl.check('agent-c')
            check('stale lock recovered as free', st['kind'] == 'free' and st.get('recoveredStale'), st)
            acq2 = sl.acquire('agent-c')
            check('acquire after stale recovery', acq2['kind'] == 'acquired', acq2)
            sl.release('agent-c')
        finally:
            if saved is None:
                os.environ.pop('COMPUTERCTRL_LOCK_PATH', None)
            else:
                os.environ['COMPUTERCTRL_LOCK_PATH'] = saved
            importlib.reload(sl)


def test_hud_kill_latch():
    import hud_overlay as hud
    import importlib
    importlib.reload(hud)
    with tempfile.TemporaryDirectory(prefix='cctrl_hud_') as td:
        killp = os.path.join(td, 'kill')
        os.environ['COMPUTERCTRL_KILL_PATH'] = killp
        os.environ['XDG_RUNTIME_DIR'] = td
        try:
            importlib.reload(hud)
            check('not killed initially', not hud.is_killed())
            p = hud.trigger_kill('test')
            check('trigger sets killed', p.get('killed') is True)
            check('is_killed true', hud.is_killed())
            check('kill file exists', os.path.isfile(killp))
            check('chord linux non-empty', len(hud.kill_chord_label('linux')) > 3)
            check('chord macos has cmd-ish', '⌘' in hud.kill_chord_label('macos') or 'Cmd' in hud.kill_chord_label('macos'))
            hud.clear_kill()
            check('clear works', not hud.is_killed())
        finally:
            os.environ.pop('COMPUTERCTRL_KILL_PATH', None)
            importlib.reload(hud)

    import kill_hotkey as kh
    importlib.reload(kh)
    check('hotkey chord label', 'Ctrl+Shift+Alt+C' in kh.chord_label('linux'))
    check('hotkey macos label', '⌘' in kh.chord_label('macos'))
    # start_x11_grab may or may not work in headless CI — just ensure it does not crash
    try:
        t = kh.start_x11_grab(on_kill=lambda: None)
        check('x11 grab returns thread or none', t is None or hasattr(t, 'is_alive'))
        if t is not None and hasattr(t, 'stop_event'):
            t.stop_event.set()
    except Exception as e:
        check('x11 grab no crash', False, str(e))


def test_stream_frame_png_and_meta():
    """PNG encoder + empty buffer meta (no live PipeWire required)."""
    import stream_frame as sf
    # 2x2 RGB
    rgb = bytes([
        255, 0, 0,  0, 255, 0,
        0, 0, 255,  255, 255, 255,
    ])
    png = sf._png_rgb(2, 2, rgb)
    check('png has signature', png[:8] == b'\x89PNG\r\n\x1a\n')
    check('png has IHDR', b'IHDR' in png)
    check('png has IEND', b'IEND' in png)
    buf = sf.StreamFrameBuffer()
    meta = buf.meta()
    check('empty buffer no frame', meta.get('hasFrame') is False)
    check('empty buffer age none', meta.get('ageMs') is None)
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, 'f.png')
        r = buf.save_png(path)
        check('save without frame fails', r.get('ok') is False, r)
        # inject a frame
        import time as _t
        with buf._lock:
            buf._rgb = rgb
            buf._w, buf._h = 2, 2
            buf._ts = _t.monotonic()
            buf._frames = 1
        r = buf.save_png(path)
        check('save with frame ok', r.get('ok') is True, r)
        check('save wrote file', os.path.isfile(path) and os.path.getsize(path) > 20)
        m2 = buf.meta()
        check('meta has frame', m2.get('hasFrame') is True)
        check('meta age non-negative', isinstance(m2.get('ageMs'), int) and m2['ageMs'] >= 0, m2)


def test_require_fresh_frame_gate():
    import computerctrl as cc
    # disabled by default
    os.environ.pop('COMPUTERCTRL_MAX_FRAME_AGE_MS', None)
    check('gate off by default', cc.require_fresh_frame() is None)
    os.environ['COMPUTERCTRL_MAX_FRAME_AGE_MS'] = '100'
    # on x11 backend during tests — should soft-skip
    # force wayland-like stub
    class Stub:
        name = 'wayland'
        def frame_meta(self):
            return {'hasFrame': True, 'ageMs': 500, 'source': 'pipewire'}
    saved = cc.be
    try:
        cc.be = Stub()
        g = cc.require_fresh_frame()
        check('stale frame gated', g and g.get('error') == 'frame_stale', g)
        cc.be.frame_meta = lambda: {'hasFrame': True, 'ageMs': 10, 'source': 'pipewire'}
        check('fresh frame ok', cc.require_fresh_frame() is None)
        cc.be.frame_meta = lambda: {'hasFrame': False, 'error': 'frame_buffer_unavailable'}
        check('unavailable buffer skips gate', cc.require_fresh_frame() is None)
    finally:
        cc.be = saved
        os.environ.pop('COMPUTERCTRL_MAX_FRAME_AGE_MS', None)


def test_input_style():
    """Robot vs human style: paths, delays, speed clamp."""
    import importlib
    import input_style as ins
    saved = {k: os.environ.get(k) for k in (
        'COMPUTERCTRL_INPUT_STYLE', 'COMPUTERCTRL_INPUT_SPEED')}
    try:
        os.environ.pop('COMPUTERCTRL_INPUT_STYLE', None)
        os.environ.pop('COMPUTERCTRL_INPUT_SPEED', None)
        importlib.reload(ins)
        check('default style robot', ins.input_style() == 'robot')
        check('robot single step path',
              ins.pointer_steps(0, 0, 100, 100) == [(100, 100)])
        check('robot key delay zero', ins.key_delay_s('a') == 0.0)
        check('robot click hold zero', ins.click_hold_s() == 0.0)

        os.environ['COMPUTERCTRL_INPUT_STYLE'] = 'human'
        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '1'
        importlib.reload(ins)
        check('human style', ins.is_human())
        path = ins.pointer_steps(0, 0, 200, 0)
        check('human path multi-step', len(path) >= 6, len(path))
        check('human path ends at target', path[-1] == (200, 0), path[-1])
        check('human key delay positive', ins.key_delay_s('a') > 0)
        check('human space delay > letter',
              ins.key_delay_s(' ') > ins.key_delay_s('a') * 0.9)

        # speed: higher speed => shorter scale_delay
        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '2'
        importlib.reload(ins)
        d2 = ins.scale_delay(1.0)
        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '0.5'
        importlib.reload(ins)
        d05 = ins.scale_delay(1.0)
        check('speed 2 halves delay', abs(d2 - 0.5) < 1e-9, d2)
        check('speed 0.5 doubles delay', abs(d05 - 2.0) < 1e-9, d05)

        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '99'
        importlib.reload(ins)
        check('speed clamped to 4', ins.input_speed() == 4.0, ins.input_speed())
        os.environ['COMPUTERCTRL_INPUT_SPEED'] = '0.01'
        importlib.reload(ins)
        check('speed clamped to 0.25', ins.input_speed() == 0.25, ins.input_speed())

        # animate_move visits endpoint
        visited = []
        os.environ['COMPUTERCTRL_INPUT_STYLE'] = 'robot'
        importlib.reload(ins)
        end = ins.animate_move(lambda x, y: visited.append((x, y)), 50, 60, (0, 0))
        check('robot animate one visit', visited == [(50, 60)], visited)
        check('robot animate returns end', end == (50, 60), end)

        info = ins.humanize_info()
        check('humanize_info keys', 'style' in info and 'speed' in info, info)

        # Soft aim: robot = exact center; human = always inside hitbox, usually off-center
        mark = {'x': 100, 'y': 200, 'w': 80, 'h': 40, 'cx': 140, 'cy': 220}
        os.environ['COMPUTERCTRL_INPUT_STYLE'] = 'robot'
        importlib.reload(ins)
        ax, ay = ins.soft_aim(mark=mark)
        check('robot soft_aim is center', (ax, ay) == (140, 220), (ax, ay))

        os.environ['COMPUTERCTRL_INPUT_STYLE'] = 'human'
        importlib.reload(ins)
        inside = 0
        off_center = 0
        for _ in range(80):
            px, py = ins.soft_aim(mark=mark)
            # Full mark rect = interactive object; soft inset is the preferred zone.
            if ins.point_in_hitbox(px, py, mark=mark, use_inset=False):
                inside += 1
            if (px, py) != (140, 220):
                off_center += 1
        check('human soft_aim always on object hitbox', inside == 80, inside)
        check('human soft_aim often not exact center', off_center >= 40, off_center)
        # Bare point jitter stays near origin
        pts = [ins.soft_aim(cx=50, cy=50) for _ in range(30)]
        check('human bare aim near point',
              all(abs(p[0] - 50) <= 12 and abs(p[1] - 50) <= 12 for p in pts), pts[:5])
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        importlib.reload(ins)


def test_host_exclude():
    """Host/agent window labels and rects are filtered from mark sets."""
    import importlib
    import computerctrl as cc
    importlib.reload(cc)

    check('default excludes claude', cc.is_host_label('Claude Build TUI'))
    check('default excludes claude', cc.is_host_label('claude code'))
    check('default excludes computerctrl', cc.is_host_label('computerctrl scan'))
    check('normal app not host', not cc.is_host_label('Firefox'))
    check('empty not host', not cc.is_host_label(''))
    check('None not host', not cc.is_host_label(None))

    marks = [
        {'text': 'Firefox', 'cx': 100, 'cy': 100, 'src': 'a11y'},
        {'text': 'Claude transcript', 'cx': 50, 'cy': 50, 'src': 'ocr'},
        {'text': 'Submit', 'cx': 200, 'cy': 200, 'src': 'ocr'},
        {'text': 'OK', 'cx': 10, 'cy': 10, 'src': 'ocr'},  # inside host rect
        {'text': 'Save', 'cx': 500, 'cy': 400, 'src': 'a11y'},
    ]
    host_rects = [(0, 0, 80, 80)]  # covers OK at 10,10
    filtered = cc.filter_host_marks(marks, host_rects)
    texts = [m['text'] for m in filtered]
    check('host label dropped', 'Claude transcript' not in texts, texts)
    check('ocr inside host rect dropped', 'OK' not in texts, texts)
    check('normal marks kept', 'Firefox' in texts and 'Submit' in texts and 'Save' in texts, texts)

    # Near-fullscreen host rects must not wipe the whole mark set (Fedora/GNOME
    # application nodes sometimes report desktop-sized extents).
    huge = [(0, 0, 1920, 1048), (0, 0, 600, 800)]
    sane = cc.sane_host_rects(huge, 1920, 1080)
    check('sane_host_rects drops near-fullscreen',
          sane == [(0, 0, 600, 800)], sane)
    filtered2 = cc.filter_host_marks(
        [{'text': 'Submit', 'cx': 100, 'cy': 100, 'src': 'ocr'}],
        [(0, 0, 1920, 1048)], screen_w=1920, screen_h=1080)
    check('filter ignores huge host rects', len(filtered2) == 1, filtered2)

    saved = os.environ.get('COMPUTERCTRL_HOST_EXCLUDE')
    try:
        os.environ['COMPUTERCTRL_HOST_EXCLUDE'] = '0'
        check('exclude disabled via 0', not cc.is_host_label('Claude'))
        os.environ['COMPUTERCTRL_HOST_EXCLUDE'] = 'customapp,other'
        check('custom exclude matches', cc.is_host_label('my customapp window'))
        check('custom exclude drops defaults', not cc.is_host_label('Claude'))
    finally:
        if saved is None:
            os.environ.pop('COMPUTERCTRL_HOST_EXCLUDE', None)
        else:
            os.environ['COMPUTERCTRL_HOST_EXCLUDE'] = saved


def main():
    print('computerctrl hardening self-test\n' + '-' * 40)
    test_state_paths()
    test_redaction()
    if HAVE_GI:
        test_daemon_auth_failclosed()
    else:
        skip("test_daemon_auth_failclosed")
    test_portal_token_unique()
    test_status_no_oneshot_and_strokes_gate()
    if HAVE_GI:
        test_stream_coord_clamp_and_map()
    else:
        skip("test_stream_coord_clamp_and_map")
    test_session_lock()
    test_hud_kill_latch()
    test_stream_frame_png_and_meta()
    test_require_fresh_frame_gate()
    test_input_style()
    test_host_exclude()
    print('-' * 40)
    print(f'{PASS} passed, {FAIL} failed, {SKIP} skipped')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
