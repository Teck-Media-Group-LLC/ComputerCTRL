#!/usr/bin/env python3
"""Authenticated client for the ComputerCTRL macOS menu-bar host.

The app is the process that owns TCC permissions and performs every protected
screen-capture, Accessibility, and input operation.  Python remains the shared
grounding/CLI layer and talks to the app over one-request-per-connection NDJSON.
"""
from __future__ import annotations

import json
import errno
import math
import os
import socket
import stat
import uuid
from pathlib import Path
from typing import Any, Optional


PROTOCOL_VERSION = 1
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_HANDSHAKE_BYTES = 64 * 1024


class MacOSAppError(RuntimeError):
    def __init__(self, code: str, message: str, detail: Optional[dict] = None):
        super().__init__(message)
        self.code = str(code or 'MACOS_APP_ERROR')
        self.detail = detail or {}


def transport_mode() -> str:
    value = os.environ.get('COMPUTERCTRL_MACOS_TRANSPORT', 'auto').strip().lower()
    aliases = {'host': 'app', 'native': 'direct', 'python': 'direct'}
    value = aliases.get(value, value)
    if value not in ('auto', 'app', 'direct'):
        raise MacOSAppError(
            'INVALID_TRANSPORT',
            'COMPUTERCTRL_MACOS_TRANSPORT must be auto, app, or direct.',
        )
    return value


def state_directory() -> Path:
    override = os.environ.get('COMPUTERCTRL_MACOS_APP_STATE', '').strip()
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    return Path.home() / 'Library' / 'Application Support' / 'ComputerCTRL'


def handshake_path() -> Path:
    override = os.environ.get('COMPUTERCTRL_MACOS_HANDSHAKE', '').strip()
    return Path(os.path.abspath(os.path.expanduser(override))) if override else state_directory() / 'broker.json'


def _read_handshake() -> dict[str, Any]:
    path = handshake_path()
    flags = os.O_RDONLY
    if hasattr(os, 'O_NOFOLLOW'):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError as error:
        raise MacOSAppError(
            'MACOS_APP_NOT_RUNNING',
            'ComputerCTRL.app is not running. Open it, then retry.',
        ) from error
    except OSError as error:
        code = 'UNSAFE_HANDSHAKE' if error.errno == errno.ELOOP else 'HANDSHAKE_UNAVAILABLE'
        raise MacOSAppError(code, 'ComputerCTRL host handshake is unavailable.') from error
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_size < 2 or info.st_size > MAX_HANDSHAKE_BYTES):
            raise MacOSAppError('UNSAFE_HANDSHAKE', 'ComputerCTRL host handshake has an unsafe owner or type.')
        if info.st_mode & 0o077:
            raise MacOSAppError('UNSAFE_HANDSHAKE', 'ComputerCTRL host handshake must be private (mode 0600).')
        with os.fdopen(descriptor, encoding='utf-8') as stream:
            descriptor = -1
            value = json.load(stream)
    except MacOSAppError:
        raise
    except Exception as error:
        raise MacOSAppError('MALFORMED_HANDSHAKE', 'ComputerCTRL host handshake is malformed.') from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if not isinstance(value, dict):
        raise MacOSAppError('MALFORMED_HANDSHAKE', 'ComputerCTRL host handshake must be a JSON object.')
    if type(value.get('version')) is not int or value.get('version') != PROTOCOL_VERSION:
        raise MacOSAppError('PROTOCOL_MISMATCH', 'ComputerCTRL.app uses an incompatible protocol version.')
    token = value.get('token')
    socket_path = value.get('socketPath')
    pid = value.get('pid')
    valid_token = (
        isinstance(token, str) and len(token) == 64
        and all(character in '0123456789abcdef' for character in token)
    )
    if (not valid_token or not isinstance(socket_path, str) or not os.path.isabs(socket_path)
            or type(pid) is not int or not 2 <= pid <= 2_147_483_647):
        raise MacOSAppError('MALFORMED_HANDSHAKE', 'ComputerCTRL host handshake is incomplete.')
    try:
        socket_info = os.lstat(socket_path)
        if not stat.S_ISSOCK(socket_info.st_mode) or socket_info.st_uid != os.getuid() or socket_info.st_mode & 0o077:
            raise MacOSAppError('UNSAFE_SOCKET', 'ComputerCTRL host socket has unsafe ownership or permissions.')
    except FileNotFoundError as error:
        raise MacOSAppError('MACOS_APP_NOT_RUNNING', 'ComputerCTRL host socket does not exist.') from error
    try:
        os.kill(pid, 0)
    except ProcessLookupError as error:
        raise MacOSAppError('STALE_HANDSHAKE', 'ComputerCTRL.app is no longer running.') from error
    except PermissionError:
        pass
    return value


def is_available() -> bool:
    try:
        handshake = _read_handshake()
        return stat.S_ISSOCK(os.lstat(handshake['socketPath']).st_mode)
    except (MacOSAppError, FileNotFoundError, OSError):
        return False


def should_use_app() -> bool:
    mode = transport_mode()
    return mode == 'app' or (mode == 'auto' and is_available())


def session_id() -> str:
    return (
        os.environ.get('COMPUTERCTRL_SESSION_ID', '').strip()
        or f'cli-{os.getppid()}'
    )


def client_pid() -> int:
    raw = os.environ.get('COMPUTERCTRL_CLIENT_PID', '').strip()
    if raw:
        try:
            value = int(raw)
            if value > 1:
                return value
        except ValueError:
            pass
    return os.getppid()


def call(method: str, params: Optional[dict[str, Any]] = None, timeout: Optional[float] = None) -> dict[str, Any]:
    if not isinstance(method, str) or not method or len(method) > 100:
        raise MacOSAppError('INVALID_ARGUMENTS', 'ComputerCTRL method must be a non-empty string of at most 100 characters.')
    if params is not None and not isinstance(params, dict):
        raise MacOSAppError('INVALID_ARGUMENTS', 'ComputerCTRL params must be an object.')
    handshake = _read_handshake()
    request_id = uuid.uuid4().hex
    request = {
        'version': PROTOCOL_VERSION,
        'token': handshake['token'],
        'sessionId': session_id(),
        'clientPid': client_pid(),
        'requestId': request_id,
        'method': str(method),
        'params': params or {},
    }
    payload = json.dumps(request, separators=(',', ':'), ensure_ascii=False).encode('utf-8') + b'\n'
    if len(payload) > 1024 * 1024:
        raise MacOSAppError('REQUEST_TOO_LARGE', 'ComputerCTRL host request exceeds 1 MiB.')
    if timeout is None:
        try:
            timeout = float(os.environ.get('COMPUTERCTRL_MACOS_RPC_TIMEOUT', '120'))
        except ValueError:
            timeout = 120.0
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout):
        raise MacOSAppError('INVALID_ARGUMENTS', 'ComputerCTRL timeout must be a finite number.')
    timeout = max(1.0, min(float(timeout), 300.0))

    data = bytearray()
    terminated = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(handshake['socketPath'])
            client.sendall(payload)
            while len(data) < MAX_RESPONSE_BYTES:
                chunk = client.recv(min(65536, MAX_RESPONSE_BYTES - len(data)))
                if not chunk:
                    break
                if b'\n' in chunk:
                    data.extend(chunk.split(b'\n', 1)[0])
                    terminated = True
                    break
                data.extend(chunk)
    except socket.timeout as error:
        raise MacOSAppError('MACOS_APP_TIMEOUT', 'ComputerCTRL.app did not answer before the local timeout.') from error
    except OSError as error:
        raise MacOSAppError('MACOS_APP_UNREACHABLE', 'ComputerCTRL.app is not reachable. Reopen it and retry.') from error

    if not data or len(data) >= MAX_RESPONSE_BYTES or not terminated:
        raise MacOSAppError('INVALID_HOST_RESPONSE', 'ComputerCTRL.app returned an empty, oversized, or unterminated response.')
    try:
        response = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MacOSAppError('INVALID_HOST_RESPONSE', 'ComputerCTRL.app returned malformed JSON.') from error
    if (not isinstance(response, dict) or type(response.get('version')) is not int
            or response.get('version') != PROTOCOL_VERSION or type(response.get('ok')) is not bool):
        raise MacOSAppError('INVALID_HOST_RESPONSE', 'ComputerCTRL.app returned an incompatible response envelope.')
    if response.get('requestId') not in (None, request_id):
        raise MacOSAppError('INVALID_HOST_RESPONSE', 'ComputerCTRL.app returned a mismatched request identifier.')
    if response.get('ok') is not True:
        failure = response.get('error') if isinstance(response.get('error'), dict) else {}
        raise MacOSAppError(
            failure.get('code', 'MACOS_APP_ERROR'),
            failure.get('message', 'ComputerCTRL.app rejected the request.'),
            failure.get('detail') if isinstance(failure.get('detail'), dict) else None,
        )
    result = response.get('result')
    if not isinstance(result, dict):
        raise MacOSAppError('INVALID_HOST_RESPONSE', 'ComputerCTRL.app returned a malformed result.')
    return result


def status() -> dict[str, Any]:
    return call('status', timeout=2.0)
