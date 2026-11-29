#!/usr/bin/env bash
# Run from the repository root inside: nix develop path:./linux#wlroots-test
# Build first: nix build path:./linux --out-link /tmp/computerctrl-wlroots-result
# COMPUTERCTRL_PYTHON=/tmp/computerctrl-wlroots-result/bin/computerctrl-python bash linux/tools/test_wlroots_headless.sh
set -euo pipefail
task_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
task_tmp=$(mktemp -d -t computerctrl-wlroots.XXXXXXXX)
task_sway_pid=''
task_recorder_pid=''
cleanup() {
    task_result=$?
    if [ "$task_result" -ne 0 ]; then
        for task_log in sway recorder; do
            if [ -f "$task_tmp/$task_log.log" ]; then cat "$task_tmp/$task_log.log" >&2; fi
        done
        if [ -f "$task_tmp/events.jsonl" ]; then tail -80 "$task_tmp/events.jsonl" >&2; fi
    fi
    for task_pid in "$task_recorder_pid" "$task_sway_pid"; do
        if [ -n "$task_pid" ]; then kill "$task_pid" 2>/dev/null || true; wait "$task_pid" 2>/dev/null || true; fi
    done
    rm -rf "$task_tmp"
    exit "$task_result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
task_python=${COMPUTERCTRL_PYTHON:-computerctrl-python}
for task_command in "$task_python" sway swaymsg grim; do command -v "$task_command" >/dev/null; done
unset DISPLAY WAYLAND_DISPLAY WAYLAND_SOCKET SWAYSOCK I3SOCK
export XDG_RUNTIME_DIR="$task_tmp/runtime"
export XDG_CONFIG_HOME="$task_tmp/config" XDG_STATE_HOME="$task_tmp/state" XDG_CACHE_HOME="$task_tmp/cache"
export COMPUTERCTRL_STATE_DIR="$task_tmp/computerctrl" COMPUTERCTRL_KILL_PATH="$task_tmp/kill"
export COMPUTERCTRL_WAYLAND_INPUT=wlroots COMPUTERCTRL_HUD=0 COMPUTERCTRL_HOTKEY=0
export COMPUTERCTRL_WL_SOCK="$task_tmp/input.sock" COMPUTERCTRL_INPUT_STYLE=robot
# Never connect to the host portal, even if the parent has a real session bus.
export DBUS_SESSION_BUS_ADDRESS="unix:path=$task_tmp/no-session-bus"
export WLR_BACKENDS=headless WLR_RENDERER=pixman WLR_LIBINPUT_NO_DEVICES=1 WLR_HEADLESS_OUTPUTS=2
mkdir -m 700 "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
cat > "$task_tmp/sway.conf" <<'CONFIG'
xwayland disable
output HEADLESS-1 mode 800x600 position 0 0 scale 1
output HEADLESS-2 mode 640x480 position -320 0 scale 2
seat seat0 fallback true
seat seat0 attach *
input type:keyboard xkb_layout de
workspace 1 output HEADLESS-1
workspace 2 output HEADLESS-2
for_window [app_id="computerctrl-wlroots-test"] move to output HEADLESS-1
for_window [app_id="computerctrl-wlroots-test"] fullscreen enable
CONFIG
sway --unsupported-gpu -c "$task_tmp/sway.conf" > "$task_tmp/sway.log" 2>&1 &
task_sway_pid=$!
for task_attempt in $(seq 1 100); do
    kill -0 "$task_sway_pid"
    task_socket=$(find "$XDG_RUNTIME_DIR" -maxdepth 1 -type s -name 'wayland-*' -print -quit)
    task_ipc=$(find "$XDG_RUNTIME_DIR" -maxdepth 1 -type s -name 'sway-ipc.*.sock' -print -quit)
    if [ -n "$task_socket" ] && [ -n "$task_ipc" ]; then break; fi
    sleep .1
done
test -n "$task_socket" && test -n "$task_ipc"
export WAYLAND_DISPLAY=${task_socket##*/} SWAYSOCK="$task_ipc"
swaymsg workspace 1 >/dev/null
"$task_python" "$task_root/tools/wlroots_event_recorder.py" "$task_tmp/events.jsonl" "$task_tmp/ready" > "$task_tmp/recorder.log" 2>&1 &
task_recorder_pid=$!
for task_attempt in $(seq 1 100); do
    kill -0 "$task_recorder_pid"
    if [ -e "$task_tmp/ready" ]; then break; fi
    sleep .1
done
test -e "$task_tmp/ready"
export PYTHONPATH="$task_root${PYTHONPATH:+:$PYTHONPATH}"
"$task_python" - "$task_tmp" <<'PY'
import json, os, sys, time
from pathlib import Path
from PIL import Image
from control_lease import ControlError
from wayland_input import start_remote, dispatch
from wlroots_protocol import unicode_keysym

directory = Path(sys.argv[1])
remote = start_remote()
try:
    assert remote.input_backend == 'wlroots'
    assert remote.capture_backend == 'grim'  # isolated bus intentionally absent
    assert remote.extent == (-320, 0, 1120, 600), remote.extent
    # Leases remain mandatory on the fallback.
    try:
        dispatch(remote, ['move', '440', '150'])
        raise AssertionError('Unleased input was accepted')
    except ControlError as denied:
        assert denied.code == 'control_required', denied
    lease = remote.control.claim('headless-test')
    context = {'session': 'headless-test', 'lease': lease['leaseToken']}
    def drive(*args):
        result = dispatch(remote, list(map(str, args)), context)
        assert result is None or result.get('ok', True), result
    time.sleep(.3)  # allow seat capabilities and focus to reach the receiver
    drive('move', 440, 150)  # full-layout screenshot -> HEADLESS-1 local (120,150)
    for button in ('left', 'right', 'middle'): drive('click', 440, 150, button)
    drive('type', 'aAéλ世🙂')
    for key in ('Enter', 'Tab', 'Escape', 'Left', 'Right', 'Up', 'Down'): drive('key', key)
    drive('key', 'ctrl+alt+super+shift+a')
    drive('scroll', 2)
    drive('drag', 440, 150, 520, 210)
    shot = dispatch(remote, ['frame', str(directory/'frame.png')], context)
    assert shot['ok'], shot
    assert Image.open(directory/'frame.png').size == (1120, 600)
    # Wait for the receiving client, rather than assuming display.roundtrip
    # means another client's socket has already been dispatched.
    deadline = time.monotonic()+5
    while True:
        events = [json.loads(line) for line in (directory/'events.jsonl').read_text().splitlines()]
        motions = [e for e in events if e['kind'] in ('enter', 'motion')]
        if any(abs(e['x']-200)<1 and abs(e['y']-210)<1 for e in motions): break
        assert time.monotonic() < deadline, events
        time.sleep(.05)
    assert any(abs(e['x']-120)<1 and abs(e['y']-150)<1 for e in motions), motions
    buttons = [e for e in events if e['kind'] == 'button']
    for code in (0x110, 0x111, 0x112):
        assert any(e['button']==code and e['pressed']==1 for e in buttons), buttons
        assert any(e['button']==code and e['pressed']==0 for e in buttons), buttons
    keys = [e for e in events if e['kind']=='key']
    pressed = [e['symbol'] for e in keys if e['pressed']==1]
    expected_text = [unicode_keysym(c) for c in 'aAéλ世🙂']
    assert pressed[:6] == expected_text, pressed
    assert ''.join(e['text'] for e in keys if e['pressed']==1)[:6] == 'aAéλ世🙂', keys
    for symbol in expected_text + [0xff0d, 0xff09, 0xff1b, 0xff51, 0xff53, 0xff52, 0xff54]:
        assert any(e['symbol']==symbol and e['pressed']==0 for e in keys), keys
    assert any(e['kind']=='modifiers' and e['depressed']==77 for e in events), events
    assert any(e['kind']=='axis' and e['axis']==0 and e['value']<0 for e in events), events
    # Emergency latch blocks new input; observing remains possible.
    drive('kill', 'headless-test')
    try:
        dispatch(remote, ['click', '440', '150'], context)
        raise AssertionError('Input after kill was accepted')
    except ControlError as stopped:
        assert stopped.code == 'killed', stopped
    assert dispatch(remote, ['frame', str(directory/'stopped.png')], context)['ok']
    print('PASS: wlroots move/buttons/Unicode/chords/scroll/drag, lease/kill, grim 1120x600')
finally:
    remote.close()
PY
