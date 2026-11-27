"""Offline contract tests for the hosted appliance smoke driver."""
import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import appliance_smoke as smoke


class DriverTests(unittest.TestCase):
    def test_fixture_waits_for_only_empty_selected_location(self):
        directory = "/awoki/workspace/smoke-fixture"
        empty = {"location": {"directory": directory}, "data": []}
        ready = {"location": {"directory": directory}, "data": [
            {"name": name, "status": {"status": "disabled"}} for name in ("awoki", "burp")
        ]}
        with mock.patch.object(smoke, "api", side_effect=[(200, empty), (200, ready)]) as request, \
             mock.patch.object(smoke.time, "sleep", return_value=None):
            smoke.check_fixture_config(directory, "test")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args, request.call_args_list[1].args)

    def test_fixture_empty_expires_and_nonempty_never_retries(self):
        directory = "/awoki/workspace/smoke-fixture"
        empty = {"location": {"directory": directory}, "data": []}
        with mock.patch.object(smoke, "api", return_value=(200, empty)) as request, \
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 31]), \
             mock.patch.object(smoke.time, "sleep", return_value=None):
            with self.assertRaises(smoke.Failure) as caught:
                smoke.check_fixture_config(directory, "test")
        self.assertEqual(caught.exception.code, "fixture_mcp_empty_timeout")
        self.assertEqual(request.call_count, 1)
        for data, reason in (
            ([{"name": "unapproved", "status": {"status": "disabled"}}], "fixture_mcp_extra"),
            ([{"name": "awoki", "status": {"status": "connected"}}], "fixture_mcp_active"),
            ([{"name": "awoki", "status": {"status": "disabled"}}], "fixture_mcp_missing"),
            ([{"name": "awoki", "status": {"status": "disabled"}},
              {"name": "awoki", "status": {"status": "disabled"}}], "fixture_mcp_shape"),
        ):
            with self.subTest(reason=reason), mock.patch.object(smoke, "api", return_value=(200, {
                "location": {"directory": directory}, "data": data,
            })) as request, mock.patch.object(smoke.time, "sleep") as sleep:
                with self.assertRaises(smoke.Failure) as caught:
                    smoke.check_fixture_config(directory, "test")
                self.assertEqual(caught.exception.code, reason)
                request.assert_called_once()
                sleep.assert_not_called()

    def test_fixture_rejects_extra_status_field_immediately(self):
        directory = "/awoki/workspace/smoke-fixture"
        response = {"location": {"directory": directory}, "data": [
            {"name": "awoki", "status": {"status": "disabled", "enabled": True}},
            {"name": "burp", "status": {"status": "disabled"}},
        ]}
        with mock.patch.object(smoke, "api", return_value=(200, response)) as request, \
             mock.patch.object(smoke.time, "sleep") as sleep:
            with self.assertRaises(smoke.Failure) as caught:
                smoke.check_fixture_config(directory, "test")
        self.assertEqual(caught.exception.code, "fixture_mcp_active")
        request.assert_called_once()
        sleep.assert_not_called()

    def test_fixture_requires_selected_location_and_exact_disabled_servers(self):
        directory = "/awoki/workspace/smoke-fixture"
        response = {"location": {"directory": directory}, "data": [
            {"name": name, "status": {"status": "disabled"}} for name in ("awoki", "burp")
        ]}
        with mock.patch.object(smoke, "api", return_value=(200, response)) as request:
            smoke.check_fixture_config(directory, "test")
        path, password = request.call_args.args
        self.assertEqual(password, "test")
        self.assertEqual(urlsplit(path).path, "/api/mcp")
        self.assertEqual(parse_qs(urlsplit(path).query), {"location[directory]": [directory]})
        for bad, reason in (
            ({"location": {"directory": "/wrong"}, "data": response["data"]}, "fixture_mcp_location"),
            ({"location": response["location"], "data": response["data"] + [
                {"name": "extra", "status": {"status": "disabled"}}]}, "fixture_mcp_extra"),
            ({"location": response["location"], "data": [
                {"name": "awoki", "status": {"status": "connected"}}, response["data"][1]]},
             "fixture_mcp_active"),
        ):
            with self.subTest(reason=reason), mock.patch.object(smoke, "api", return_value=(200, bad)):
                with self.assertRaises(smoke.Failure) as caught:
                    smoke.check_fixture_config(directory, "test")
                self.assertEqual(caught.exception.code, reason)

    @unittest.skipUnless(os.environ.get("OPENCODE_NATIVE_BIN"), "explicit pinned native binary required")
    def test_native_packaged_layout_session(self):
        binary = os.environ["OPENCODE_NATIVE_BIN"]
        with tempfile.TemporaryDirectory(prefix="appliance-native-", dir=os.environ.get("TMPDIR")) as temporary:
            root = Path(temporary)
            home = root / "home"
            config_dir = home / ".config/opencode"
            fixture = root / "workspace/smoke-fixture"
            config_dir.mkdir(parents=True)
            fixture.mkdir(parents=True)
            # Mimic the baked /awoki project config and writable workspace, but
            # disable every integration at both levels before native startup.
            disabled = {"update": "disable", "share": "disabled", "automations": False,
                        "warming": False, "snapshots": False, "plugin": [],
                        "mcp": {"burp": {"type": "remote", "url": "http://127.0.0.1:1", "enabled": False},
                                "awoki": {"type": "local", "command": ["/usr/bin/false"], "enabled": False}}}
            (root / "opencode.jsonc").write_text(json.dumps(disabled), encoding="utf-8")
            (fixture / "opencode.json").write_text(json.dumps(disabled), encoding="utf-8")
            (config_dir / "opencode.json").write_text(json.dumps({
                "update": "disable", "share": "disabled", "automations": False,
                "warming": False, "snapshots": False, "plugin": [],
            }), encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            password = "disposable-local-test-only"
            env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "USER": "fixture", "LOGNAME": "fixture",
                   "LANG": "C.UTF-8", "XDG_DATA_HOME": str(home / "data"),
                   "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
                   "OPENCODE_CONFIG_DIR": str(config_dir), "OPENCODE_DISABLE_AUTOUPDATE": "1",
                   "OPENCODE_PASSWORD": password}
            proc = subprocess.Popen([binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                                    cwd=root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                with mock.patch.object(smoke, "URL", f"http://127.0.0.1:{port}"):
                    info: object = None
                    for _ in range(60):
                        if proc.poll() is not None:
                            self.fail("native exited before health")
                        try:
                            status, info = smoke.api("/api/info", password)
                        except smoke.Failure:
                            status = 0
                        if status == 200:
                            break
                        time.sleep(0.5)
                    else:
                        self.fail("native health timeout")
                    smoke.check_health(password)
                    self.assertIsInstance(info, dict)
                    assert isinstance(info, dict)
                    self.assertEqual(info["version"], smoke.VERSION)
                    smoke.check_fixture_config(str(fixture), password)
                    title = "native disposable session"
                    status, created = smoke.api("/api/session", password, "POST", {
                        "title": title, "location": {"directory": str(fixture)}})
                    self.assertIn(status, (200, 201))
                    sid = smoke.session(created, title)
                    assert isinstance(created, dict) and isinstance(created.get("data"), dict)
                    self.assertEqual(created["data"]["location"]["directory"], str(fixture))
                    status, read = smoke.api("/api/session/" + sid, password)
                    self.assertEqual(status, 200)
                    smoke.session(read, title, sid)
                    assert isinstance(read, dict) and isinstance(read.get("data"), dict)
                    self.assertEqual(read["data"]["location"]["directory"], str(fixture))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_public_categories_never_repeat_private_output(self):
        self.assertEqual(smoke.build_category(b"SECRET npm error 404 not found"), "npm_dependency")
        self.assertEqual(smoke.build_category(b"SECRET arbitrary server output"), "unclassified")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaises(smoke.Failure) as caught:
                smoke.command([sys.executable, "-c", "print('SECRET'); raise SystemExit(1)"],
                              {"PATH": os.environ.get("PATH", ""), "HOME": os.environ["HOME"]},
                              "install", 5)
        self.assertEqual(caught.exception.code, "install_failed")
        self.assertNotIn("SECRET", output.getvalue() + str(caught.exception))

    def test_session_requires_same_id_and_title(self):
        good = {"data": {"id": "session_12345678", "title": "benign"}}
        self.assertEqual(smoke.session(good, "benign", "session_12345678"), "session_12345678")
        for data in ({"data": {"id": "session_12345678", "title": "changed"}},
                     {"data": {"id": "session_other123", "title": "benign"}},
                     {"data": {"id": "!", "title": "benign"}}):
            with self.assertRaises(smoke.Failure):
                smoke.session(data, "benign", "session_12345678")

    def test_local_api_auth_and_no_redirect(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/")
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != "Basic b3BlbmNvZGU6dGVzdA==":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{}')
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"version":"2.4.1","pid":10}')

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        old_url = smoke.URL
        try:
            smoke.URL = "http://127.0.0.1:" + str(server.server_port)
            smoke.check_health("test")
            with self.assertRaises(smoke.Failure) as caught:
                smoke.api("/redirect", "test")
            self.assertEqual(caught.exception.code, "api_redirect_denied")
        finally:
            smoke.URL = old_url
            server.shutdown()
            worker.join(timeout=3)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
