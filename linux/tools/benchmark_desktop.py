#!/usr/bin/env python3
"""Read-only timings of the installed desktop CLI; no input is injected."""
import argparse
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import time

parser = argparse.ArgumentParser()
parser.add_argument('--out', required=True)
parser.add_argument('--samples', type=int, default=3)
parser.add_argument('--region', help='Optional screenshot region x,y,w,h')
args = parser.parse_args()
root = Path(args.out).expanduser().resolve()
root.mkdir(parents=True, exist_ok=True, mode=0o700)
cli = shutil.which('computerctrl')
if not cli:
    raise SystemExit('Install ComputerCtrl first')
work = [('screenshot', ['screenshot', str(root/'screenshot.png')]),
        ('status', ['status']), ('inspect', ['inspect']),
        ('scan', ['scan', str(root/'scan.png'), '--no-cache'])]
if args.region:
    work += [('regionScan', ['scan',str(root/'region.png'),'--no-cache','--region',args.region]),
             ('cachedRegionScan', ['scan',str(root/'cached-region.png'),'--region',args.region])]
report = {}
for name, command in work:
    times = []
    for _ in range(max(1, args.samples)):
        start = time.perf_counter()
        result = subprocess.run([cli,*command], capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise SystemExit(f'{name} failed: {result.stderr or result.stdout}')
        times.append(round((time.perf_counter()-start)*1000,2))
    report[name] = {'medianMs':statistics.median(times),'samplesMs':times}
    print(name,report[name],flush=True)
(root/'timings.json').write_text(json.dumps(report,indent=2))
(root/'timings.json').chmod(0o600)
