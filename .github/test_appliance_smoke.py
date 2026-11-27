"""Offline contract tests for the hosted appliance smoke driver."""
import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import appliance_smoke as smoke


class DriverTests(unittest.TestCase):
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
        for bad in (
            {"location": {"directory": "/wrong"}, "data": response["data"]},
            {"location": response["location"], "data": []},
            {"location": response["location"], "data": response["data"] + [
                {"name": "extra", "status": {"status": "disabled"}}]},
            {"location": response["location"], "data": [
                {"name": "awoki", "status": {"status": "connected"}}, response["data"][1]]},
        ):
            with self.subTest(bad=bad), mock.patch.object(smoke, "api", return_value=(200, bad)):
                with self.assertRaises(smoke.Failure) as caught:
                    smoke.check_fixture_config(directory, "test")
                self.assertEqual(caught.exception.code, "fixture_mcp_not_off")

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
