from __future__ import annotations

import os
import selectors
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

import runtime_safety
from code_search import engine


_HOLD_LOCK = """
import fcntl
import sys
with open(sys.argv[1], "a+") as handle:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    print("locked", flush=True)
    sys.stdin.read(1)
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
"""

_PROBE_LOCK = """
import fcntl
import sys
with open(sys.argv[1], "a+") as handle:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("blocked")
    else:
        print("acquired")
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
"""


@unittest.skipIf(engine.fcntl is None, "requires POSIX advisory locks")
class CodeIndexLockTests(unittest.TestCase):
    def subprocess_options(self, project_dir: Path) -> dict:
        return {
            "cwd": str(project_dir),
            "env": runtime_safety.credential_free_environment({"PATH": os.defpath}),
            "text": True,
        }

    @contextmanager
    def held_by_process(self, project_dir: Path):
        lock_path = project_dir / "index" / "code-index.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _HOLD_LOCK, str(lock_path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            **self.subprocess_options(project_dir),
        )
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=5), "lock holder did not become ready")
            self.assertEqual(process.stdout.readline().strip(), "locked")
            yield lock_path
        finally:
            try:
                _, stderr = process.communicate(input="release", timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                self.fail("lock holder did not exit after release")
            self.assertEqual(process.returncode, 0, stderr)

    def probe_from_process(self, project_dir: Path) -> str:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _PROBE_LOCK,
             str(project_dir / "index" / "code-index.lock")],
            capture_output=True, timeout=5, check=True,
            **self.subprocess_options(project_dir),
        )
        return result.stdout.strip()

    def test_uncontended_lock_excludes_another_process_and_releases(self):
        with tempfile.TemporaryDirectory() as td:
            project_dir = Path(td)
            with engine._index_lock(project_dir, timeout_seconds=0):
                self.assertEqual(self.probe_from_process(project_dir), "blocked")
            self.assertEqual(self.probe_from_process(project_dir), "acquired")

    def test_contention_times_out_then_same_lock_can_be_acquired(self):
        with tempfile.TemporaryDirectory() as td:
            project_dir = Path(td)
            with self.held_by_process(project_dir) as lock_path:
                lock_path.write_text("persistent lock file\n", encoding="utf-8")
                original_inode = lock_path.stat().st_ino
                started = time.monotonic()
                with self.assertRaises(engine.CodeIndexLockTimeout) as caught:
                    with engine._index_lock(project_dir, timeout_seconds=0.15):
                        self.fail("contended lock was acquired")
                elapsed = time.monotonic() - started
                self.assertGreaterEqual(elapsed, 0.12)
                self.assertLess(elapsed, 2.0)
                self.assertIsInstance(caught.exception, TimeoutError)
                self.assertEqual(caught.exception.index_failure, {
                    "phase": "index_lock", "lock_path": str(lock_path), "timeout_seconds": 0.15,
                })
                self.assertIn("waiting for code index lock", str(caught.exception))
                self.assertEqual(lock_path.stat().st_ino, original_inode)
                self.assertEqual(self.probe_from_process(project_dir), "blocked")
            with engine._index_lock(project_dir, timeout_seconds=0):
                self.assertEqual(lock_path.stat().st_ino, original_inode)
                self.assertEqual(lock_path.read_text(encoding="utf-8"), "persistent lock file\n")
                self.assertEqual(self.probe_from_process(project_dir), "blocked")
            self.assertEqual(self.probe_from_process(project_dir), "acquired")

    def test_exception_in_critical_section_releases_lock(self):
        with tempfile.TemporaryDirectory() as td:
            project_dir = Path(td)
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                with engine._index_lock(project_dir, timeout_seconds=0):
                    raise RuntimeError("fixture failure")
            self.assertEqual(self.probe_from_process(project_dir), "acquired")


if __name__ == "__main__":
    unittest.main()
