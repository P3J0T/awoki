"""Unit gates for isolation, HTTP error preservation and child cleanup."""
import os
import select
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import time
import io
from types import SimpleNamespace
from unittest.mock import patch

import native


class SupportTests(unittest.TestCase):
    def test_partial_startup_closes_all_owned_pipe_descriptors(self):
        def open_fds():
            result = set()
            for path in Path('/proc/self/fd').iterdir():
                try:
                    os.fstat(int(path.name))
                except OSError:
                    continue
                result.add(int(path.name))
            return result

        real_pipe = os.pipe
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            unrelated_read, unrelated_write = real_pipe()
            try:
                cases = [(mode, attempt) for mode in ('first_pipe', 'second_pipe', 'popen', 'missing_cwd')
                         for attempt in range(3)]
                for mode, attempt in cases:
                    with self.subTest(failure=mode, attempt=attempt):
                        before = open_fds()
                        allocated = []

                        def acquire():
                            if (mode == 'first_pipe' and not allocated) or (mode == 'second_pipe' and len(allocated) == 2):
                                raise OSError('injected pipe allocation failure')
                            ends = real_pipe()
                            allocated.extend(ends)
                            return ends

                        child = native.Child([sys.executable, '-c', 'pass'],
                            base / 'nonexistent' if mode == 'missing_cwd' else base, native.clean_env(base))
                        try:
                            with patch.object(native.os, 'pipe', side_effect=acquire):
                                if mode == 'popen':
                                    with patch.object(native.subprocess, 'Popen', side_effect=OSError('injected owner launch failure')):
                                        with self.assertRaisesRegex(OSError, 'injected owner launch failure'):
                                            child.__enter__()
                                else:
                                    with self.assertRaises(OSError):
                                        child.__enter__()
                            # No signal/close may reach an unrelated descriptor.
                            os.write(unrelated_write, b'x')
                            self.assertEqual(os.read(unrelated_read, 1), b'x')
                            self.assertEqual(open_fds(), before,
                                             f'runner-owned descriptors leaked on {mode}: {open_fds() - before}')
                        finally:
                            # Keep RED failure injection from leaking into later cases.
                            for fd in allocated:
                                if fd in open_fds():
                                    os.close(fd)
            finally:
                os.close(unrelated_read)
                os.close(unrelated_write)

    def test_readiness_failure_after_launch_preserves_eof_cleanup(self):
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            env = native.clean_env(base)
            outsider = subprocess.Popen(native.env_command([sys.executable, '-c', 'import time; time.sleep(300)'], env),
                                        env={}, start_new_session=True)
            child = native.Child([sys.executable, '-c', 'import time; time.sleep(300)'], base, env)
            read = child._read
            endpoints, host_fd = [], []

            def fail_after_owner_launch(timeout=0):
                result = read(timeout)
                if not endpoints and child.records and 'pid' in child.records[0]:
                    endpoints.extend([child.report, child.control])
                    host_fd.append(os.pidfd_open(child.records[0]['pid']))
                    raise RuntimeError('injected readiness failure after owner launch')
                return result

            try:
                with patch.object(child, '_read', side_effect=fail_after_owner_launch):
                    with self.assertRaisesRegex(RuntimeError, 'injected readiness failure after owner launch'):
                        child.__enter__()
                self.assertEqual(child.owner.returncode, 0)
                self.assertTrue(any(record.get('clean') is True for record in child.records))
                self.assertTrue(select.select(host_fd, [], [], 1)[0], 'launched host survived control EOF')
                for fd in endpoints:
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                self.assertIsNone(outsider.poll(), 'startup cleanup signalled unrelated process')
            finally:
                for fd in host_fd:
                    if not select.select([fd], [], [], 0)[0]:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    os.close(fd)
                outsider.kill()
                outsider.wait(timeout=3)

    def test_server_log_is_bounded_and_redacted(self):
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            output = io.StringIO('x' * 300000 + ' Basic dXNlcjpwYXNz opaque-secret')
            server = native.Server(Path('/unused'), base, {}, output)
            server.password = 'opaque-secret'
            server.process = SimpleNamespace(pid=1)
            with patch.object(native, 'EVIDENCE_DIR', base):
                server._save_log()
            paths = list(base.glob('e2e-server-*.log'))
            self.assertEqual(len(paths), 1)
            text = paths[0].read_text()
            self.assertLessEqual(len(text), 131200, 'unbounded host diagnostics retained')
            self.assertIn('TRUNCATED', text)
            self.assertNotIn('opaque-secret', text)
            self.assertNotIn('dXNlcjpwYXNz', text)

    def test_system_configuration_presence_fails_closed_before_launch(self):
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            system = base / 'system-config'
            env = native.clean_env(base)
            isolated = native.isolated_config_env(base, env, system_roots=[system])
            self.assertEqual(isolated['OPENCODE_CONFIG_PROJECT_DISABLE'], '1')
            self.assertEqual(isolated['OPENCODE_CONFIG_CONTENT'], '{}')
            system.mkdir()
            with self.assertRaisesRegex(RuntimeError, 'cannot exclude system configuration'):
                native.isolated_config_env(base, env, system_roots=[system])
            system.rmdir()
            system.symlink_to(base / 'absent-target')
            with self.assertRaisesRegex(RuntimeError, 'cannot exclude system configuration'):
                native.isolated_config_env(base, env, system_roots=[system])

    def test_unresponsive_host_cleanup_is_bounded(self):
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            ready = base / 'ready'
            script = 'import signal,time,sys; signal.signal(signal.SIGTERM,signal.SIG_IGN); open(sys.argv[1],"w").close(); time.sleep(300)'
            start = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, 'unresponsive fixture'):
                with native.Child([sys.executable, '-c', script, str(ready)], base, native.clean_env(base)) as host:
                    deadline = time.monotonic() + 3
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(ready.exists())
                    raise TimeoutError('unresponsive fixture')
            self.assertIsNotNone(host.poll())
            self.assertLess(time.monotonic() - start, 6)

    def test_runner_death_still_cleans_owned_subtree(self):
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            pidfile = base / 'pids.json'
            script = '''import native,sys,time,json
from pathlib import Path
base=Path(sys.argv[1])
host_code="import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(300)'],start_new_session=True); open(sys.argv[1],'w').write(str(p.pid)); time.sleep(300)"
child=native.Child([sys.executable,'-c',host_code,str(base/'detached.pid')],base,native.clean_env(base))
host=child.__enter__()
while not (base/'detached.pid').exists(): time.sleep(.01)
(base/'pids.json').write_text(json.dumps([host.pid,child.owner.pid,int((base/'detached.pid').read_text())]))
time.sleep(300)
'''
            import json
            env = native.clean_env(base)
            env['PYTHONPATH'] = str(Path(__file__).parent)
            runner = subprocess.Popen(native.env_command([sys.executable, '-c', script, str(base)], env),
                                      env={}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            fds = []
            try:
                deadline = time.monotonic() + 3
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(pidfile.exists(), 'runner fixture not ready')
                fds = [os.pidfd_open(pid) for pid in json.loads(pidfile.read_text())]
                runner.kill()
                runner.wait(timeout=3)
                self.assertTrue(select.select([fds[0]], [], [], 6)[0], 'runner death leaked host')
                self.assertTrue(select.select([fds[2]], [], [], 6)[0], 'broken report pipe leaked detached descendant')
                self.assertTrue(select.select([fds[1]], [], [], 1)[0], 'owner did not terminate after cleanup')
            finally:
                if runner.poll() is None:
                    runner.kill()
                runner.wait(timeout=3)
                for fd in fds:
                    if not select.select([fd], [], [], 0)[0]:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    os.close(fd)

    def test_detached_descendants_are_owned_even_after_forced_host_exit(self):
        for force_host_exit in (False, True):
            with self.subTest(force_host_exit=force_host_exit), tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
                base = Path(tmp)
                pidfile = base / 'detached.pid'
                script = '''import subprocess,sys,time,signal
p = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(300)'], start_new_session=True)
open(sys.argv[1], 'w').write(str(p.pid))
while True: time.sleep(1)
'''
                outsider = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],
                                            start_new_session=True)
                owned_fd = None
                try:
                    start = time.monotonic()
                    with native.Child([sys.executable, '-c', script, str(pidfile)], base, native.clean_env(base)) as host:
                        deadline = time.monotonic() + 3
                        while not pidfile.exists() and time.monotonic() < deadline:
                            time.sleep(.01)
                        self.assertTrue(pidfile.exists(), 'test host did not start detached descendant')
                        owned_fd = os.pidfd_open(int(pidfile.read_text()))
                        if force_host_exit:
                            host_fd = os.pidfd_open(host.pid)
                            try:
                                signal.pidfd_send_signal(host_fd, signal.SIGKILL)
                            finally:
                                os.close(host_fd)
                            host.wait(timeout=3)
                    self.assertTrue(select.select([owned_fd], [], [], 1)[0], 'detached MCP descendant survived cleanup')
                    self.assertLess(time.monotonic() - start, 6, 'cleanup exceeded bounded budget')
                    self.assertIsNone(outsider.poll(), 'unrelated worker was killed')
                finally:
                    if owned_fd is not None:
                        if not select.select([owned_fd], [], [], 0)[0]:
                            signal.pidfd_send_signal(owned_fd, signal.SIGKILL)
                        os.close(owned_fd)
                    outsider.kill()
                    outsider.wait(timeout=3)

    def test_environment_does_not_inherit_provider_or_proxy_credentials(self):
        self.assertTrue(hasattr(native, 'clean_env'), 'explicit environment allowlist is not implemented')
        os.environ['OPENAI_API_KEY'] = 'must-not-inherit'
        os.environ['HTTPS_PROXY'] = 'must-not-inherit'
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            env = native.clean_env(Path(tmp))
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertNotIn('HTTPS_PROXY', env)
            self.assertEqual(env['TMPDIR'], str(Path(tmp) / 'tmp'))
            self.assertTrue(env['HOME'].startswith(tmp))

    def test_supervisor_kills_children_even_on_exception(self):
        process = None
        with tempfile.TemporaryDirectory(dir=native.SCRATCH) as tmp:
            with self.assertRaisesRegex(RuntimeError, 'intentional'):
                with native.Child([sys.executable, '-c', 'import time; time.sleep(300)'],
                                  Path(tmp), native.clean_env(Path(tmp))) as process:
                    self.assertIsNone(process.poll())
                    raise RuntimeError('intentional')
        assert process is not None
        self.assertIsNotNone(process.poll())

    def test_redaction_removes_both_password_and_basic_header(self):
        value = native.redact('password=opaque-secret Basic dXNlcjpwYXNz', ['opaque-secret'])
        self.assertNotIn('opaque-secret', value)
        self.assertNotIn('dXNlcjpwYXNz', value)


if __name__ == '__main__':
    unittest.main()
