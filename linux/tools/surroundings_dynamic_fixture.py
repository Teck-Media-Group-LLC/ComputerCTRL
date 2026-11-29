#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk, GLib
path=Path(sys.argv[1]);state={'pid':os.getpid(),'changes':0,'dialog':False}
window=Gtk.Window(title='Surroundings Dynamic Test');window.set_default_size(900,500);window.set_position(Gtk.WindowPosition.CENTER)
row=Gtk.Box(spacing=45,margin=50);window.add(row)
left=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=20);right=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=20)
row.pack_start(left,True,True,0);row.pack_start(right,True,True,0)
for box in (left,right):box.pack_start(Gtk.Label(label='Local observation test'),False,False,0)
a=Gtk.Button(label='Left anchor');b=Gtk.Button(label='Right anchor')
left.pack_start(a,False,False,0);right.pack_start(b,False,False,0)
label=Gtk.Label(label='State ALPHA');left.pack_start(label,False,False,0)
right.pack_start(Gtk.Label(label='Opens a disposable dialog'),False,False,0)
def save():
 tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(state));tmp.chmod(0o600);tmp.replace(path)
def change(*_):state['changes']+=1;label.set_text('State BRAVO');save()
def dialog(*_):
 d=Gtk.Dialog(title='Surroundings Dialog',transient_for=window,modal=True);d.set_default_size(700,350);d.set_position(Gtk.WindowPosition.CENTER_ON_PARENT)
 d.get_content_area().add(Gtk.Label(label='Dialog OPEN'))
 d.add_button('Dismiss dialog',Gtk.ResponseType.CLOSE)
 state['dialog']=True;save()
 def close(*_):state['dialog']=False;save();d.destroy()
 d.connect('response',close);d.show_all();d.present()
a.connect('clicked',change);b.connect('clicked',dialog)
window.connect('destroy',Gtk.main_quit);window.maximize();window.show_all();window.present();GLib.timeout_add(600,lambda:save() or False);Gtk.main()
