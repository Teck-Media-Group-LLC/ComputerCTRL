#!/usr/bin/env python3
"""Only operates on the explicitly started, PID-checked local HTML fixture."""
import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

parser=argparse.ArgumentParser()
parser.add_argument('--source',required=True)
parser.add_argument('--label',required=True)
parser.add_argument('--visual',action='store_true')
args=parser.parse_args()
sys.path.insert(0,args.source)
import computerctrl as cc
import desktop_accessibility as da
import control_client

root=Path.home()/'.local/state/computerctrl/browser-improvement'
pid=int((root/'pid').read_text())
if str(root/'fixture.html').encode() not in Path(f'/proc/{pid}/cmdline').read_bytes():
    raise RuntimeError('Owned browser fixture is unavailable')
os.environ['COMPUTERCTRL_SESSION_ID']='browser-readback-'+str(os.getpid())
view=da.snapshot(window='ComputerCtrl Browser Test')
window=next(w for w in view['windows'] if w['pid']==pid and w['active'])
field=next(c for c in view['controls'] if c['name']=='Test value' and c['role']=='entry')
control_client.claim('Browser fixture benchmark',ttl=300)
samples=[]
try:
    cc.be._checked_input('ui_interact',field['id'],field['name'],field['role'],'focus')
    cc._FOCUS_EXPECTATION=(window['name'],'Test value')
    for value in ['First browser sample','Another browser sample','CCTRLQA1002'] if args.visual else ['café 日本語 🙂','Second exact sample','Third exact sample','Fourth exact sample','Fifth exact sample']:
        cc.guarded_key('ctrl+a')
        started=time.perf_counter()
        try:
            if args.visual:
                with patch.object(da,'focused_text',return_value=None): result=cc.paste(value)
            else:result=cc.paste(value)
            verified=True
        except RuntimeError as error:
            if 'UNVERIFIED' not in str(error):raise
            verified=False
        elapsed=(time.perf_counter()-started)*1000
        actual=da.read_text_target(field)['value']
        if actual!=value:raise RuntimeError('Fixture value differs; no repeat attempted')
        samples.append({'ms':round(elapsed,2),'verified':verified,'actualValueCorrect':True})
    report={'label':args.label,'visualFallback':args.visual,'samples':samples,
            'medianMs':round(statistics.median(s['ms'] for s in samples),2)}
    (root/(args.label+'.json')).write_text(json.dumps(report,indent=2))
    print(json.dumps(report))
finally:control_client.release()
