#!/usr/bin/env python3
"""Disposable native Wayland window for end-to-end desktop-control checks.

Only this window's synthetic input is recorded. Close it to end the fixture.
"""
import json
import os
from pathlib import Path
import sys
import time
import argparse
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib

parser = argparse.ArgumentParser()
parser.add_argument('state_path')
parser.add_argument('--title', default='Desktop Control Test')
args = parser.parse_args()
path = Path(args.state_path)
path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
state = {'text': '', 'clicks': 0, 'checked': False, 'events': [], 'pid': os.getpid()}
window = Gtk.Window(title=args.title)
window.set_default_size(850, 600)
window.set_position(Gtk.WindowPosition.CENTER)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin=30)
window.add(box)
box.pack_start(Gtk.Label(label='Desktop Control Test — temporary local fixture'), False, False, 0)
entry = Gtk.Entry()
entry.set_placeholder_text('Test text')
entry.get_accessible().set_name('Test text')
box.pack_start(entry, False, False, 0)
button = Gtk.Button(label='Apply test')
box.pack_start(button, False, False, 0)
export_button = Gtk.Button(label='Export test PNG')
box.pack_start(export_button, False, False, 0)
check = Gtk.CheckButton(label='Test checkbox')
box.pack_start(check, False, False, 0)
result = Gtk.Label(label='Waiting for test input')
box.pack_start(result, False, False, 0)
canvas = Gtk.EventBox()
canvas.add(Gtk.Label(label='Pointer and scroll test area'))
canvas.set_hexpand(True)
canvas.set_vexpand(True)
canvas.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                  Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK |
                  Gdk.EventMask.SMOOTH_SCROLL_MASK)
box.pack_start(canvas, True, True, 0)

def save():
    state.update(text=entry.get_text(), checked=check.get_active(),
                 focused=window.is_active(), updated=time.time())
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state))
    tmp.chmod(0o600)
    tmp.replace(path)

def clicked(*_):
    state['clicks'] += 1
    result.set_text(f'Applied {state["clicks"]}: {entry.get_text()}')
    save()

def export_clicked(*_):
    output = path.with_suffix('.png')
    output.write_bytes(b'\x89PNG\r\n\x1a\n')  # In-progress file must not verify as a complete export.
    output.chmod(0o600)
    result.set_text('Export queued')
    def finish():
        from PIL import Image, ImageDraw
        image = Image.new('RGB', (320,160), 'white')
        ImageDraw.Draw(image).text((20,20), 'ComputerCtrl disposable export', fill='black')
        image.save(output, format='PNG')
        result.set_text('Export complete')
        save()
        return False
    GLib.timeout_add(600, finish)

def event(_widget, ev):
    state['events'] = (state['events'] + [{
        'type': str(ev.type), 'x': ev.x, 'y': ev.y,
        'rootX': ev.x_root, 'rootY': ev.y_root,
    }])[-100:]
    save()
    return False

entry.connect('changed', lambda *_: save())
button.connect('clicked', clicked)
export_button.connect('clicked', export_clicked)
check.connect('toggled', lambda *_: save())
for signal in ('button-press-event', 'button-release-event', 'motion-notify-event', 'scroll-event'):
    canvas.connect(signal, event)
window.connect('notify::is-active', lambda *_: save())
window.connect('destroy', Gtk.main_quit)
window.show_all()
window.present()
GLib.idle_add(save)
Gtk.main()
