#!/usr/bin/env python3
"""Black-box validation for the private standard action-plan CLI."""
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'computerctrl.py'


def run(plan_path: Path):
    env = {**os.environ, 'COMPUTERCTRL_BACKEND': 'x11'}
    return subprocess.run(
        [sys.executable, str(SCRIPT), 'actions', str(plan_path)],
        env=env, text=True, capture_output=True, timeout=10,
    )


def main():
    with tempfile.TemporaryDirectory(prefix='computerctrl-actions-test-') as raw:
        root = Path(raw)
        plan = root / 'plan.json'
        plan.write_text(json.dumps({
            'version': 1,
            'actions': [{'type': 'wait', 'seconds': 0}, {'type': 'screenshot'}],
        }), encoding='utf-8')
        plan.chmod(0o600)
        result = run(plan)
        assert result.returncode == 0, result.stderr or result.stdout
        payload = json.loads(result.stdout)
        assert payload['success'] is True
        assert payload['optimized'] is False
        assert payload['count'] == 2
        assert stat.S_IMODE(plan.stat().st_mode) == 0o600

        plan.chmod(0o644)
        rejected = run(plan)
        assert rejected.returncode == 2
        failure = json.loads(rejected.stdout)
        assert failure['success'] is False
        assert '0600' in failure['error']
    print('ok  private action batch accepted and unsafe plan rejected')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
