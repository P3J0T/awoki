from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".harness/bin/wait-qdrant"


class QdrantReadinessTests(unittest.TestCase):
    """Real local HTTP responses exercise the shared host/container probe code."""

    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                with self.server.lock:
                    self.server.paths.append(self.path)
                    status = self.server.statuses.get(self.path, 404)
                    trickle = self.server.trickle
                try:
                    if trickle:
                        # Every byte arrives before the socket timeout, while
                        # the complete headers exceed the overall deadline.
                        self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                        self.wfile.flush()
                        for _ in range(30):
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            time.sleep(0.15)
                        self.wfile.write(b"\r\n\r\n")
                    else:
                        self.send_response(status)
                        if status in (301, 302, 307, 308):
                            self.send_header("Location", "/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.lock = threading.Lock()
        cls.server.paths = []
        cls.server.statuses = {}
        cls.server.trickle = False
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with self.server.lock:
            self.server.paths = []
            self.server.statuses = {"/readyz": 200, "/": 200}
            self.server.trickle = False
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root),
            "AWOKI_ROOT": str(self.root), "AWOKI_QDRANT_WAIT_SECONDS": "1",
            "AWOKI_QDRANT_HOST_URL": f"http://127.0.0.1:{self.server.server_port}",
            # A dependency readiness check must not depend on inherited proxy settings.
            "HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
            "NO_PROXY": "", "no_proxy": "",
        }

    def configure(self, ready=200, root=200, *, trickle=False):
        with self.server.lock:
            self.server.paths = []
            self.server.statuses = {"/readyz": ready, "/": root}
            self.server.trickle = trickle

    def run_wait(self):
        started = time.monotonic()
        result = subprocess.run(
            [str(SCRIPT)], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=max(5, int(self.env["AWOKI_QDRANT_WAIT_SECONDS"]) + 2)
            if self.env["AWOKI_QDRANT_WAIT_SECONDS"].isdigit() else 5,
        )
        return result, time.monotonic() - started

    def paths(self):
        with self.server.lock:
            return list(self.server.paths)

    def minimal_path(self, *, curl):
        bindir = self.root / "minimal-bin"
        bindir.mkdir(exist_ok=True)
        for name in ("bash", "dirname", "cat", "sleep", *(("curl",) if curl else ())):
            source = shutil.which(name)
            self.assertIsNotNone(source, f"test requires {name}")
            target = bindir / name
            if not target.exists():
                target.symlink_to(source)
        self.env["PATH"] = str(bindir)

    def test_ready_endpoint_succeeds_without_root_or_stdout(self):
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.paths(), ["/readyz"])

    def test_explicit_unready_and_auth_errors_never_fall_back_to_root(self):
        for status in (401, 403, 500, 503):
            with self.subTest(status=status):
                self.configure(ready=status, root=200)
                result, _ = self.run_wait()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self.paths(), ["/readyz"])

    def test_legacy_missing_or_unsupported_endpoint_allows_root(self):
        for status in (404, 405):
            with self.subTest(status=status):
                self.configure(ready=status, root=204)
                result, _ = self.run_wait()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.paths(), ["/readyz", "/"])

    def test_legacy_root_must_also_succeed(self):
        self.configure(ready=404, root=503)
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.paths(), ["/readyz", "/"])

    def test_redirects_cannot_substitute_another_readiness_endpoint(self):
        self.configure(ready=302, root=200)
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.paths(), ["/readyz"])

    def test_trickled_headers_do_not_extend_total_deadline(self):
        self.configure(trickle=True)
        result, elapsed = self.run_wait()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(self.paths(), ["/readyz"])

    def test_refused_connection_has_bounded_failure_and_no_stdout(self):
        self.env["AWOKI_QDRANT_HOST_URL"] = "http://127.0.0.1:1"
        result, elapsed = self.run_wait()
        self.assertEqual(result.returncode, 1)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(result.stdout, "")

    def test_curl_only_host_preserves_readiness_and_legacy_semantics(self):
        self.minimal_path(curl=True)
        for status, expected, paths in (
            (200, 0, ["/readyz"]), (503, 1, ["/readyz"]),
            (404, 0, ["/readyz", "/"]), (302, 1, ["/readyz"]),
        ):
            with self.subTest(status=status):
                self.configure(ready=status)
                # These positive cases test HTTP semantics, not the scheduler's
                # ability to start a new process inside a one-second budget.
                self.env["AWOKI_QDRANT_WAIT_SECONDS"] = "5" if expected == 0 else "1"
                result, elapsed = self.run_wait()
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(self.paths(), paths)
                self.assertLess(elapsed, 6 if expected == 0 else 2.5)

    def test_completed_curl_success_survives_a_host_clock_tick(self):
        self.minimal_path(curl=True)
        # Advance the shell counter after curl has completed successfully,
        # reproducing a tick between its transfer and the caller's result check.
        # The transfer receives the bounded, rounded --max-time argument.
        startup = self.root / "clock-tick.bash"
        startup.write_text("export AWOKI_TEST_PROBE_PID=$$\ntrap 'SECONDS=$((SECONDS + 2))' USR1\n")
        self.env["BASH_ENV"] = str(startup)
        fake_curl = self.root / "minimal-bin/curl"
        fake_curl.unlink()
        fake_curl.write_text(
            "#!" + sys.executable + "\n"
            "import os, signal, sys\n"
            "assert sys.argv[1] == '-q'\n"
            "assert 0 < int(sys.argv[sys.argv.index('--max-time') + 1]) <= 2\n"
            "print('200', flush=True)\n"
            "os.kill(int(os.environ['AWOKI_TEST_PROBE_PID']), signal.SIGUSR1)\n"
        )
        fake_curl.chmod(0o755)
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_curl_clock_tick_cannot_remove_the_legacy_fallback_budget(self):
        self.minimal_path(curl=True)
        startup = self.root / "clock-tick.bash"
        startup.write_text("export AWOKI_TEST_PROBE_PID=$$\ntrap 'SECONDS=$((SECONDS + 1))' USR1\n")
        self.env["BASH_ENV"] = str(startup)
        fake_curl = self.root / "minimal-bin/curl"
        fake_curl.unlink()
        fake_curl.write_text(
            "#!" + sys.executable + "\n"
            "import os, signal, sys\n"
            "if sys.argv[-1].endswith('/readyz'):\n"
            " print('404', flush=True)\n"
            " os.kill(int(os.environ['AWOKI_TEST_PROBE_PID']), signal.SIGUSR1)\n"
            "else:\n"
            " print('200', flush=True)\n"
        )
        fake_curl.chmod(0o755)
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_curl_trickled_headers_do_not_extend_total_deadline(self):
        self.minimal_path(curl=True)
        self.configure(trickle=True)
        result, elapsed = self.run_wait()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertLess(elapsed, 2.5)

    def test_curl_user_config_cannot_enable_redirects_or_retries(self):
        self.minimal_path(curl=True)
        (self.root / ".curlrc").write_text("location\nretry = 100\nretry-delay = 10\n")
        for status in (302, 503):
            with self.subTest(status=status):
                self.configure(ready=status)
                result, elapsed = self.run_wait()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self.paths(), ["/readyz"])
                self.assertLess(elapsed, 2.5)

    def test_missing_http_clients_cannot_accept_an_open_tcp_port(self):
        self.minimal_path(curl=False)
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 127)
        self.assertIn("verify Qdrant HTTP readiness", result.stderr)
        self.assertEqual(self.paths(), [])

    def test_invalid_timeouts_fail_before_any_network_request(self):
        for timeout in ("0", "-1", "1.5", "1000000", "1+1", "01"):
            with self.subTest(timeout=timeout):
                self.env["AWOKI_QDRANT_WAIT_SECONDS"] = timeout
                result, _ = self.run_wait()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.paths(), [])

    def test_failure_does_not_echo_credentials_from_override_url(self):
        self.env["AWOKI_QDRANT_HOST_URL"] = "http://fixture-user:fixture-secret@127.0.0.1:1"
        result, _ = self.run_wait()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("fixture-user", result.stdout + result.stderr)
        self.assertNotIn("fixture-secret", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
