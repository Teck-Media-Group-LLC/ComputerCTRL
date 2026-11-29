#!/usr/bin/env python3
"""Owned GTK fixtures; all actions driven through the installed adapter."""
import os,subprocess,time,json
from pathlib import Path
root=Path.home()/'.local/state/computerctrl'/('stress-'+time.strftime('%Y%m%d-%H%M%S'))
root.mkdir(parents=True,mode=0o700)
runtime=(Path.home()/'.local/share/computerctrl/runtime').resolve()
python=str(runtime/'bin/computerctrl-python');lib=runtime/'libexec/computerctrl'
children=[]
try:
 for letter in ['A','B']:
  children.append(subprocess.Popen([python,str(lib/'tools/desktop_fixture.py'),str(root/(letter+'.json')),'--title','ComputerCtrl Stress '+letter],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
 deadline=time.monotonic()+8
 while not all((root/(letter+'.json')).exists() for letter in ['A','B']):
  if time.monotonic()>deadline:raise RuntimeError('Fixtures did not start')
  time.sleep(.05)
 env={**os.environ,'COMPUTERCTRL_PYTHON':python,'TEST_ROOT':str(root),'TEST_ADAPTER':str(lib/'computerctrl-mcp.mjs')}
 result=subprocess.run([os.environ.get('COMPUTERCTRL_NODE', 'node'),str(Path(__file__).with_suffix('.mjs'))],env=env,timeout=120)
 print('Evidence:',root,flush=True)
 raise SystemExit(result.returncode)
finally:
 for child in children:
  if child.poll() is None:
   child.terminate()
   try:child.wait(timeout=5)
   except subprocess.TimeoutExpired:child.kill();child.wait()
