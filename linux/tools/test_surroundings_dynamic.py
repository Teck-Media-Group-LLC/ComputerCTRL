#!/usr/bin/env python3
from pathlib import Path
import os,sys,time,subprocess
root=Path.home()/'.local/state/computerctrl'/('surroundings-dynamic-'+time.strftime('%Y%m%d-%H%M%S'));root.mkdir(parents=True,mode=0o700)
runtime=(Path.home()/'.local/share/computerctrl/runtime').resolve()
fixture_log=(root/'fixture.log').open('w')
p=subprocess.Popen([str(runtime/'bin/computerctrl-python'),str(Path(__file__).with_name('surroundings_dynamic_fixture.py')),str(root/'state.json')],stdout=fixture_log,stderr=fixture_log)
try:
 for _ in range(60):
  if (root/'state.json').exists():break
  time.sleep(.1)
 env={**os.environ,'TEST_ROOT':str(root),'TEST_ADAPTER':str(runtime/'libexec/computerctrl/computerctrl-mcp.mjs'),'COMPUTERCTRL_PYTHON':str(runtime/'bin/computerctrl-python')}
 r=subprocess.run([os.environ.get('COMPUTERCTRL_NODE', 'node'),str(Path(__file__).with_suffix('.mjs'))],env=env,timeout=90)
 print('Evidence:',root,flush=True);raise SystemExit(r.returncode)
finally:
 if p.poll() is None:p.terminate();p.wait(timeout=5)
 fixture_log.close()
