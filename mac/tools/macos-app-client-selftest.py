#!/usr/bin/env python3
"""Display-free protocol/security tests for macos_app_client.py."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
os.sys.path.insert(0, str(ROOT))

import macos_app_client as client


def serve_once(socket_path: Path, token: str, *, failure: bool = False, terminated: bool = True):
    ready = threading.Event()
    observed = {}

    def run():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(socket_path))
            os.chmod(socket_path, 0o600)
            server.listen(1)
            ready.set()
            connection, _ = server.accept()
            with connection:
                request = json.loads(connection.makefile('rb').readline())
                observed.update(request)
                assert request['token'] == token
                response = {
                    'version': 1,
                    'requestId': request['requestId'],
                    'ok': not failure,
                }
                if failure:
                    response['error'] = {'code': 'AUTOMATION_PAUSED', 'message': 'paused'}
                else:
                    response['result'] = {'alive': True, 'echoMethod': request['method']}
                connection.sendall(json.dumps(response).encode() + (b'\n' if terminated else b''))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(2)
    return thread, observed


def main() -> int:
    with tempfile.TemporaryDirectory(prefix='computerctrl-app-client-') as directory:
        root = Path(directory)
        handshake = root / 'broker.json'
        socket_path = root / 'host.sock'
        token = 'a' * 64
        os.environ['COMPUTERCTRL_MACOS_TRANSPORT'] = 'app'
        os.environ['COMPUTERCTRL_MACOS_HANDSHAKE'] = str(handshake)
        os.environ['COMPUTERCTRL_SESSION_ID'] = 'protocol-selftest'

        thread, observed = serve_once(socket_path, token)
        handshake.write_text(json.dumps({
            'version': 1,
            'pid': os.getpid(),
            'socketPath': str(socket_path),
            'token': token,
        }))
        os.chmod(handshake, 0o600)
        result = client.call('status', timeout=2)
        thread.join(2)
        assert result == {'alive': True, 'echoMethod': 'status'}
        assert observed['sessionId'] == 'protocol-selftest'
        assert observed['version'] == 1
        print('ok  authenticated request and correlated response')

        socket_path.unlink()
        thread, _ = serve_once(socket_path, token, failure=True)
        try:
            client.call('move', {'x': 1, 'y': 2}, timeout=2)
            raise AssertionError('expected host error')
        except client.MacOSAppError as error:
            assert error.code == 'AUTOMATION_PAUSED'
        thread.join(2)
        print('ok  structured host failures stay structured')

        socket_path.unlink()
        thread, _ = serve_once(socket_path, token, terminated=False)
        try:
            client.call('status', timeout=2)
            raise AssertionError('expected unterminated response rejection')
        except client.MacOSAppError as error:
            assert error.code == 'INVALID_HOST_RESPONSE'
        thread.join(2)
        print('ok  unterminated host response rejected')

        os.chmod(handshake, 0o644)
        try:
            client.call('status', timeout=2)
            raise AssertionError('expected unsafe handshake rejection')
        except client.MacOSAppError as error:
            assert error.code == 'UNSAFE_HANDSHAKE'
        print('ok  group/world-readable handshake rejected')

        os.chmod(handshake, 0o600)
        target = root / 'broker-target.json'
        handshake.replace(target)
        handshake.symlink_to(target)
        try:
            client.call('status', timeout=2)
            raise AssertionError('expected symlink rejection')
        except client.MacOSAppError as error:
            assert error.code == 'UNSAFE_HANDSHAKE'
        print('ok  symlinked handshake rejected')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
