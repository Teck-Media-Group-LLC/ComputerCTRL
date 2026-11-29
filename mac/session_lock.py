#!/usr/bin/env python3
"""Exclusive computer-use session lock (cleanroom design).

Prevents two agent sessions from driving the same desktop control plane at
once. File lives under XDG_RUNTIME_DIR (preferred) or state dir. Semantics:

  acquired  — we hold the lock (fresh or re-entrant same session_id)
  blocked   — another live session holds it
  free      — no lock / recovered stale PID

Not a security boundary against a hostile same-user process — only coordination.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

def _runtime_or_state() -> str:
    rt = os.environ.get('XDG_RUNTIME_DIR')
    if rt:
        return os.path.join(rt, 'computerctrl')
    xdg = os.environ.get('XDG_STATE_HOME')
    if xdg:
        return os.path.join(xdg, 'computerctrl')
    if sys.platform == 'darwin':
        return os.path.join(
            os.path.expanduser('~/Library/Application Support'), 'computerctrl'
        )
    return os.path.join(os.path.expanduser('~/.local/state'), 'computerctrl')

def lock_path() -> str:
    override = os.environ.get('COMPUTERCTRL_LOCK_PATH')
    if override:
        return os.path.expanduser(override)
    return os.path.join(_runtime_or_state(), 'session.lock')

def _is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False

def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        if 'sessionId' not in data or 'pid' not in data:
            return None
        return data
    except Exception:
        return None

def _write_exclusive(path: str, payload: dict[str, Any]) -> bool:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, json.dumps(payload).encode('utf-8'))
    finally:
        os.close(fd)
    return True

def check(session_id: str) -> dict[str, Any]:
    """Non-mutating status of the lock."""
    path = lock_path()
    existing = _read(path)
    if not existing:
        return {'kind': 'free', 'path': path}
    if existing.get('sessionId') == session_id:
        return {'kind': 'held_by_self', 'path': path, 'lock': existing}
    pid = int(existing.get('pid') or 0)
    if _is_running(pid):
        return {
            'kind': 'blocked',
            'path': path,
            'by': existing.get('sessionId'),
            'pid': pid,
            'lock': existing,
        }
    # stale
    try:
        os.unlink(path)
    except OSError:
        pass
    return {'kind': 'free', 'path': path, 'recoveredStale': True}

def acquire(session_id: str, holder: str | None = None) -> dict[str, Any]:
    """Acquire exclusive lock for session_id. Re-entrant for same id."""
    path = lock_path()
    status = check(session_id)
    if status['kind'] == 'held_by_self':
        return {'kind': 'acquired', 'fresh': False, 'path': path, 'lock': status.get('lock')}
    if status['kind'] == 'blocked':
        return {
            'kind': 'blocked',
            'path': path,
            'by': status.get('by'),
            'pid': status.get('pid'),
            'message': (
                f'ComputerCTRL input is in use by session {status.get("by")!r} '
                f'(pid {status.get("pid")}). Finish or kill that session first.'
            ),
        }
    payload = {
        'sessionId': session_id,
        'pid': os.getpid(),
        'acquiredAt': int(time.time() * 1000),
        'holder': holder or os.environ.get('COMPUTERCTRL_SESSION_ID') or f'pid-{os.getpid()}',
    }
    if _write_exclusive(path, payload):
        return {'kind': 'acquired', 'fresh': True, 'path': path, 'lock': payload}
    # race: someone else won
    status = check(session_id)
    if status['kind'] == 'held_by_self':
        return {'kind': 'acquired', 'fresh': False, 'path': path, 'lock': status.get('lock')}
    return {
        'kind': 'blocked',
        'path': path,
        'by': status.get('by'),
        'pid': status.get('pid'),
        'message': 'ComputerCTRL lock race lost; another session holds the desktop.',
    }

def release(session_id: str) -> dict[str, Any]:
    """Release if we own the lock. Idempotent."""
    path = lock_path()
    existing = _read(path)
    if not existing:
        return {'kind': 'free', 'path': path}
    if existing.get('sessionId') != session_id:
        return {
            'kind': 'not_owner',
            'path': path,
            'by': existing.get('sessionId'),
        }
    try:
        os.unlink(path)
    except OSError as e:
        return {'kind': 'error', 'path': path, 'message': str(e)}
    return {'kind': 'released', 'path': path}
