#!/usr/bin/env python3
"""Private persistent CLI worker for the stdio MCP adapter.

One request at a time, no socket/listening service, no automatic input retries.
The CLI remains responsible for authorization, target checks and stop handling.
"""
import contextlib
import io
import json
import sys
import computerctrl


class BoundedOutput(io.StringIO):
    def __init__(self, limit):
        super().__init__()
        self.limit = limit
        self.size = 0

    def write(self, text):
        self.size += len(text.encode())
        if self.size > self.limit:
            raise RuntimeError('Command output exceeded its limit')
        return super().write(text)


def main():
    while True:
        line = sys.stdin.buffer.readline(2 * 1024 * 1024 + 1)
        if not line:
            return
        if len(line) > 2 * 1024 * 1024:
            raise RuntimeError('Worker request exceeds 2 MiB')
        request = json.loads(line)
        args = request.get('args')
        if not isinstance(args, list) or not args or not all(isinstance(arg,str) for arg in args):
            raise ValueError('Expected nonempty string argument array')
        limit = min(16 * 1024 * 1024, max(1024, int(request.get('limit', 4 * 1024 * 1024))))
        output, errors = BoundedOutput(limit), BoundedOutput(limit)
        code = 0
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                if hasattr(computerctrl.be, '_stream_geom'):
                    computerctrl.be._stream_geom = None
                code = computerctrl.main(args) or 0
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code,int) else 1
        except Exception as exc:
            code = 1
            # The adapter redacts value-bearing inputs before surfacing errors.
            errors = io.StringIO(str(exc)[:2000])
        print(json.dumps({'id': request['id'], 'code':code,
                          'stdout':output.getvalue(), 'stderr':errors.getvalue()}), flush=True)


if __name__ == '__main__':
    main()
