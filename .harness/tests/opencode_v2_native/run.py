#!/usr/bin/env python3
"""Run maintained real-OpenCode gates without inheriting provider credentials."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

import native

HERE = Path(__file__).resolve().parent
SUITES = {
    'support': ['test_support', 'test_runner', 'test_assertions'],
    'transport': ['test_transport', 'test_inference', 'test_mcp'],
    'port': ['test_port'],
    'budget': ['test_output_limit'],
}


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, value):
        for stream in self.streams:
            stream.write(value)
            stream.flush()
        return len(value)

    def flush(self):
        for stream in self.streams:
            stream.flush()


def cases(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from cases(case)
        else:
            yield case


def selected_inputs():
    """Canonical explicit selections, including inputs needed by nested runners."""
    result = ['--root', str(native.SUBJECT_ROOT), '--cli', str(native.DEFAULT_CLI),
              '--python', str(native.DEFAULT_PYTHON), '--scratch-dir', str(native.SCRATCH),
              '--node-modules', str(native.DEPENDENCY_ROOT), '--evidence-dir', str(native.EVIDENCE_DIR)]
    if native.PLUGIN_PATH:
        result.extend(['--plugin', str(native.PLUGIN_PATH)])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=native.SUBJECT_ROOT,
                        help='checkout under test; source copied into disposable test state')
    parser.add_argument('--cli', type=Path, default=native.DEFAULT_CLI)
    parser.add_argument('--python', type=Path, default=native.DEFAULT_PYTHON,
                        help='pinned Python with Awoki MCP dependencies')
    parser.add_argument('--plugin', type=Path, help='candidate file/directory inside --root; default .opencode/plugins/awoki-continuity/')
    parser.add_argument('--scratch-dir', type=Path, default=native.SCRATCH)
    parser.add_argument('--node-modules', '--dependency-root', dest='dependency_root', type=Path,
                        help='plugin node_modules; default AWOKI_PLUGIN_NODE_MODULES or ROOT/node_modules')
    parser.add_argument('--suite', choices=[*SUITES, 'all'], default='all')
    parser.add_argument('--evidence-dir', type=Path, default=native.EVIDENCE_DIR)
    parser.add_argument('--list', action='store_true')
    args = parser.parse_args(argv)
    native.SUBJECT_ROOT = args.root.resolve()
    native.DEFAULT_CLI = args.cli.absolute()
    # Preserve the venv executable path: resolving its symlink drops venv sys.prefix.
    native.DEFAULT_PYTHON = args.python.absolute()
    native.PLUGIN_PATH = args.plugin.resolve() if args.plugin else None
    native.EVIDENCE_DIR = args.evidence_dir.resolve()
    native.SCRATCH = args.scratch_dir.resolve()
    native.SCRATCH.mkdir(parents=True, exist_ok=True)
    native.DEPENDENCY_ROOT = Path(args.dependency_root or os.environ.get('AWOKI_PLUGIN_NODE_MODULES')
                                  or native.SUBJECT_ROOT / 'node_modules').resolve()
    if not (native.SUBJECT_ROOT / '.harness/manifest.json').is_file():
        parser.error('--root must contain .harness/manifest.json')
    if native.PLUGIN_PATH and not native.PLUGIN_PATH.is_relative_to(native.SUBJECT_ROOT):
        parser.error('--plugin must be inside --root; execution must use an isolated copy')
    for executable in (native.DEFAULT_CLI, native.DEFAULT_PYTHON):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            parser.error('missing installed executable: ' + str(executable))
    names = [name for group in (SUITES.values() if args.suite == 'all' else [SUITES[args.suite]]) for name in group]
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    if args.list:
        for case in cases(suite):
            print(case.id())
        return 0
    native.EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    log_path = native.EVIDENCE_DIR / f'e2e-{args.suite}-{stamp}.log'

    def interrupt(signum, frame):
        # KeyboardInterrupt unwinds server context managers; unlike SIGKILL it
        # permits process-group cleanup. Every I/O operation is also bounded.
        raise KeyboardInterrupt('native integration run timed out or interrupted')

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGALRM, signal.SIGTERM)}
    signal.alarm(240)
    try:
        with log_path.open('w') as log:
            tee = Tee(sys.stdout, log)
            with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
                print(f'suite={args.suite} subject={native.SUBJECT_ROOT} cli={native.DEFAULT_CLI}')
                print('inference=SYNTHETIC_LOCAL_FIXTURE model_quality=NOT_TESTED')
                with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
                    identity = subprocess.run(native.env_command(['git', 'rev-parse', 'HEAD'], native.clean_env(Path(tmp))),
                                              env={}, cwd=native.SUBJECT_ROOT, capture_output=True, timeout=10)
                    if identity.returncode:
                        raise RuntimeError('cannot identify checkout revision')
                    print('subject_head=' + identity.stdout.decode().strip())
                result = unittest.TextTestRunner(stream=tee, verbosity=2).run(suite)
                print('port_acceptance=' + ('NOT_RUN' if args.suite in ('support', 'transport') else
                      'PASS' if result.wasSuccessful() else 'FAIL'))
                print('evidence=' + str(log_path))
                return 0 if result.wasSuccessful() else 1
    finally:
        signal.alarm(0)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == '__main__':
    raise SystemExit(main())
