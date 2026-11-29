#!/usr/bin/env python3
"""Isolated browser app + independent server oracle; desktop input uses MCP."""
import json, os, shutil, subprocess, threading, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT=Path.home()/'.local/state/computerctrl'/('complex-'+time.strftime('%Y%m%d-%H%M%S'))
ROOT.mkdir(parents=True,mode=0o700)
PROFILE=ROOT/'profile';(PROFILE/'Default').mkdir(parents=True)
DOWNLOADS=ROOT/'downloads';DOWNLOADS.mkdir()
(PROFILE/'Default/Preferences').write_text(json.dumps({'download':{'default_directory':str(DOWNLOADS),'prompt_for_download':False}}))
state={'submissions':[],'exports':0,'pageLoads':0}
lock=threading.Lock()
HTML='''<!doctype html><meta charset="utf-8"><title>ComputerCtrl Complex Test</title>
<style>body{font:20px sans-serif;margin:45px;max-width:900px}input{font-size:20px;width:650px;margin:15px}button,a{font-size:20px;margin:15px}input[type=checkbox]{width:auto}</style>
<h1>Purchase request test</h1><a href="/reference" target="_blank">Open reference tab</a>
<div id="form"><label>Request title<input id="title" aria-label="Request title"></label><br>
<label>Contact email<input id="email" aria-label="Contact email"></label><br>
<button id="next">Review request</button><p id="error" role="alert"></p></div>
<div id="review" hidden><h2>Review your request</h2><p id="summary"></p>
<label><input type="checkbox" id="confirm">Confirm request</label><br><button id="save">Save request</button></div>
<p id="status">Ready for input</p><div id="done" hidden><a href="/export" download="request.json">Export JSON</a></div>
<script>
const by=id=>document.getElementById(id);let record;
function show(r){record=r;by('form').hidden=true;by('review').hidden=true;by('done').hidden=false;by('status').textContent='Saved request: '+r.title;}
fetch('/state').then(r=>r.json()).then(s=>{if(s.submissions.length)show(s.submissions[0]);});
by('next').onclick=()=>{if(!by('title').value||!by('email').value.includes('@')){by('error').textContent='Enter a title and a valid email';return;}record={title:by('title').value,email:by('email').value};by('summary').textContent=record.title+' / '+record.email;by('form').hidden=true;by('review').hidden=false;by('status').textContent='Review ready';};
by('save').onclick=async()=>{if(!by('confirm').checked){by('status').textContent='Confirmation required';return;}by('save').disabled=true;by('status').textContent='Saving request';const r=await fetch('/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(record)});show(await r.json());};
</script>'''
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def response(self,body,kind='application/json',attachment=False):
  data=body.encode();self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(data)))
  if attachment:self.send_header('Content-Disposition','attachment; filename="request.json"')
  self.end_headers();self.wfile.write(data)
 def do_GET(self):
  if self.path=='/':
   with lock:state['pageLoads']+=1
   self.response(HTML,'text/html; charset=utf-8')
  elif self.path=='/reference':self.response('<title>ComputerCtrl Reference Test</title><h1>Reference code: ALPHA 42</h1>','text/html')
  elif self.path=='/state':
   with lock:self.response(json.dumps(state))
  elif self.path=='/export':
   with lock:
    state['exports']+=1;self.response(json.dumps(state['submissions'][0],ensure_ascii=False),attachment=True)
  else:self.send_error(404)
 def do_POST(self):
  if self.path!='/save':self.send_error(404);return
  data=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  time.sleep(.65)
  with lock:state['submissions'].append(data)
  self.response(json.dumps(data))
server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
runtime=(Path.home()/'.local/share/computerctrl/runtime').resolve()
env={**os.environ,'COMPUTERCTRL_PYTHON':str(runtime/'bin/computerctrl-python'),'TEST_ROOT':str(ROOT),'TEST_PROFILE':str(PROFILE),'TEST_ORIGIN':f'http://127.0.0.1:{server.server_port}','TEST_ADAPTER':str(runtime/'libexec/computerctrl/computerctrl-mcp.mjs')}
chrome=shutil.which('google-chrome-stable') or shutil.which('google-chrome')
log=open(ROOT/'chrome.log','w')
p=subprocess.Popen([chrome,f'--user-data-dir={PROFILE}','--no-first-run','--no-default-browser-check','--disable-background-networking','--force-renderer-accessibility',env['TEST_ORIGIN']],stdout=log,stderr=log,start_new_session=True)
try:
 result=subprocess.run([os.environ.get('COMPUTERCTRL_NODE', 'node'),str(Path(__file__).with_name('complex_browser_test.mjs'))],env=env,timeout=180)
 (ROOT/'server-oracle.json').write_text(json.dumps(state,ensure_ascii=False,indent=2))
 print('Evidence:',ROOT,flush=True)
 raise SystemExit(result.returncode)
finally:
 server.shutdown()
 # Only processes whose command line names our unique disposable profile.
 for entry in Path('/proc').iterdir():
  if not entry.name.isdigit():continue
  try:
   cmd=(entry/'cmdline').read_bytes()
   if (b'--user-data-dir='+str(PROFILE).encode()) in cmd and b'chrome' in cmd:os.kill(int(entry.name),15)
  except (OSError,ProcessLookupError):pass
 try:p.wait(timeout=5)
 except subprocess.TimeoutExpired:p.terminate()
