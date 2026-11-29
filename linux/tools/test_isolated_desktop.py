#!/usr/bin/env python3
"""Run under dbus-run-session. Tests use only an owned Xvfb/GTK fixture."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

parser = argparse.ArgumentParser()
parser.add_argument('--xvfb', default=shutil.which('Xvfb'))
parser.add_argument('--registry', default=shutil.which('at-spi2-registryd'))
args = parser.parse_args()
if not args.xvfb:
    raise SystemExit('Xvfb is required; run in a separate dbus-run-session')
repo = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(repo))
with tempfile.TemporaryDirectory(prefix='computerctrl-isolated-') as folder:
    root = Path(folder)
    read_fd, write_fd = os.pipe()
    server = subprocess.Popen([args.xvfb,'-displayfd',str(write_fd),'-screen','0','1280x800x24',
                               '-nolisten','tcp'], pass_fds=(write_fd,),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(write_fd)
    with os.fdopen(read_fd) as reader:
        display = reader.readline().strip()
    if not display:
        raise RuntimeError('Isolated display did not start')
    os.environ.update(DISPLAY=':'+display, GDK_BACKEND='x11', XDG_SESSION_TYPE='x11',
                      COMPUTERCTRL_BACKEND='x11', COMPUTERCTRL_STATE_DIR=str(root/'state'),
                      COMPUTERCTRL_LOCK_PATH=str(root/'lock'), COMPUTERCTRL_SESSION_ID='isolated')
    os.environ.pop('WAYLAND_DISPLAY',None)
    os.environ.pop('AT_SPI_BUS_ADDRESS',None)
    os.environ['GIO_USE_VFS'] = 'local'
    fixture = worker = registry = None
    try:
        if args.registry:
            from gi.repository import Gio
            bus = Gio.bus_get_sync(Gio.BusType.SESSION,None)
            address = bus.call_sync('org.a11y.Bus','/org/a11y/bus','org.a11y.Bus',
                                    'GetAddress',None,None,Gio.DBusCallFlags.NONE,3000,None).unpack()[0]
            os.environ['AT_SPI_BUS_ADDRESS'] = address
            registry = subprocess.Popen([args.registry],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            time.sleep(.3)
        fixture = subprocess.Popen([sys.executable,str(repo/'tools/desktop_fixture.py'),str(root/'fixture.json')],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for _ in range(60):
            if (root/'fixture.json').exists(): break
            time.sleep(.1)
        window = subprocess.check_output(['xdotool','search','--name','^Desktop Control Test$'],text=True).splitlines()[0]
        subprocess.run(['xdotool','windowfocus','--sync',window],check=True)
        import desktop_accessibility as da
        for _ in range(30):
            view = da.snapshot(window='Desktop Control Test')
            if view['windows'] and view['windows'][0]['active']: break
            time.sleep(.1)
        assert view['windows'][0]['active'],view
        field = next(c for c in view['controls'] if c['name']=='Test text')
        checkbox = next(c for c in view['controls'] if c['name']=='Test checkbox')
        assert da.interact(field['id'],field['name'],field['role'],'focus')['deliveryVerified']
        assert da.interact(checkbox['id'],checkbox['name'],checkbox['role'],'click')['deliveryVerified']
        da.interact(field['id'],field['name'],field['role'],'focus')
        da.require_focus('Desktop Control Test','Test text')
        try:
            da.require_focus('A different window','Test text')
            raise AssertionError('Wrong focus accepted')
        except RuntimeError: pass
        worker = subprocess.Popen([sys.executable,str(repo/'command_worker.py')],
                                  stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        def command(number, argv):
            worker.stdin.write(json.dumps({'id':number,'args':argv})+'\n');worker.stdin.flush()
            response = json.loads(worker.stdout.readline())
            assert response['id']==number,response
            return response
        assert command(1,['inspect','--window','Desktop Control Test'])['code']==0
        assert command(2,['type','isolated test','--expect-window','Desktop Control Test','--expect-field','Test text'])['code']==0
        response = command(3,['inspect','--window','Desktop Control Test','--include-text'])
        after=json.loads(response['stdout'])
        assert next(c for c in after['controls'] if c['name']=='Test text')['value']=='isolated test'
        assert command(4,['type','MUST NOT ARRIVE','--expect-window','Wrong window'])['code']!=0
        assert json.loads((root/'fixture.json').read_text())['text']=='isolated test'
        old = checkbox['id']
        fixture.terminate();fixture.wait(timeout=5)
        replacement=root/'replacement.json'
        fixture=subprocess.Popen([sys.executable,str(repo/'tools/desktop_fixture.py'),str(replacement)],
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for _ in range(60):
            if replacement.exists(): break
            time.sleep(.1)
        try:
            da.interact(old,checkbox['name'],checkbox['role'],'click')
            raise AssertionError('Replaced app accepted an old target')
        except (RuntimeError,ValueError): pass
        assert not json.loads(replacement.read_text())['checked']
        print(json.dumps({'isolatedNativeFocus':True,'checkboxStateVerified':True,
                          'workerSeesUpdatedText':True,'wrongWindowInputRejected':True,
                          'replacedApplicationTargetRejected':True}))
    finally:
        for process in (worker,fixture,registry,server):
            if process is not None and process.poll() is None:
                process.terminate()
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill();process.wait()
