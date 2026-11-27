"""Transparent stdio observation, never an MCP server or response fixture.

Forward every byte unchanged to/from the subject's actual server process. Record
only JSON-RPC method, tool identity, and bounded session_id metadata. No other tool
arguments, model responses, headers, user content or tool outputs are recorded.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trace', required=True, type=Path)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if command[:2] != ['/usr/bin/env', '-i']:
        parser.error('subject process must use explicit env -i')
    child = subprocess.Popen(command, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=sys.stderr, start_new_session=False)
    assert child.stdin and child.stdout
    buffer = b''
    try:
        with selectors.DefaultSelector() as selector, args.trace.open('a', buffering=1) as trace:
            selector.register(sys.stdin.fileno(), selectors.EVENT_READ, 'input')
            selector.register(child.stdout.fileno(), selectors.EVENT_READ, 'output')
            output_open = True
            while output_open:
                for key, event in selector.select(timeout=1):
                    data = os.read(key.fd, 65536)
                    if key.data == 'output':
                        if not data:
                            output_open = False
                            break
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                        continue
                    if not data:
                        selector.unregister(key.fd)
                        child.stdin.close()
                        continue
                    buffer += data
                    while b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        try:
                            request = json.loads(line)
                            record = {'method': str(request.get('method', 'response'))}
                            if record['method'] == 'tools/call':
                                params = request.get('params', {})
                                record['tool'] = str(params.get('name', ''))[:200]
                                sid = params.get('arguments', {}).get('session_id')
                                if isinstance(sid, str):
                                    record['session_id'] = sid[:256]
                            trace.write(json.dumps(record) + '\n')
                        except (ValueError, TypeError, AttributeError):
                            # Observation cannot repair or replace malformed wire data.
                            trace.write('{"method":"unparseable"}\n')
                    if len(buffer) > 2_000_000:
                        raise RuntimeError('MCP observation input line exceeded budget')
                    child.stdin.write(data)
                    child.stdin.flush()
            return child.wait(timeout=5)
    finally:
        with contextlib.suppress(ProcessLookupError):
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


if __name__ == '__main__':
    raise SystemExit(main())
