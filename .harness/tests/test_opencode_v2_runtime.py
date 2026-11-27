"""V2 appliance boundaries. CLI/Docker fixtures never certify a native runtime."""
from __future__ import annotations

import base64
import http.server
import threading
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / ".harness/bin"


class OpenCodeV2RuntimeTests(unittest.TestCase):
    def test_image_installs_v2_family_at_validated_resolved_version(self):
        dockerfile = (ROOT / "Dockerfile.opencode").read_text()
        self.assertIn('latest) opencode_spec="@opencode/cli@latest"', dockerfile)
        self.assertIn('opencode_spec="@opencode/cli@${OPENCODE_SAFE_VERSION}"', dockerfile)
        self.assertIn('resolved_opencode="$(awoki-opencode-version)"', dockerfile)
        self.assertIn('awoki-opencode-version --validate-safe "$OPENCODE_SAFE_VERSION"', dockerfile)
        self.assertIn('"@opencode/plugin@${resolved_opencode}" "@opencode/client@${resolved_opencode}"', dockerfile)
        self.assertNotIn("opencode-ai", dockerfile)
        critical = json.loads((ROOT / ".harness/runtime-dependencies.lock.json").read_text())["critical_runtime"]
        self.assertEqual(critical["opencode_cli"]["package"], "@opencode/cli")
        self.assertEqual(critical["opencode_cli"]["expected_major"], 2)
        self.assertEqual(critical["opencode_plugin_api"]["package"], "@opencode/plugin")
        self.assertEqual(critical["opencode_sdk_api"]["package"], "@opencode/client")
        self.assertEqual(critical["opencode_cli"]["tested_version"], "2.4.1")

    def test_health_requires_real_info_shape_and_wrong_password_denial(self):
        password = "v2-fixture-only-secret"
        authorization = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        payload = {"version": "2.4.1", "pid": 123, "hostname": "fixture", "urls": [], "paths": {"tmp": "/fixture/tmp"}}
        requests = []
        accept_any = False

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if self.path != "/api/info":
                    self.send_response(404)
                    self.end_headers()
                    return
                if not accept_any and self.headers.get("Authorization") != authorization:
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                secret = Path(td) / "password"
                secret.write_text(password)
                secret.chmod(0o600)
                command = [str(BIN / "opencode-web-health"), "--url", f"http://127.0.0.1:{server.server_port}", "--password-file", str(secret)]
                def probe():
                    result = subprocess.run(command, text=True, capture_output=True, timeout=10)
                    self.assertNotIn(password, result.stdout + result.stderr)
                    return result
                healthy = probe()
                self.assertEqual(healthy.returncode, 0, healthy.stderr)
                self.assertIn("version=2.4.1", healthy.stdout)
                self.assertGreaterEqual(len(requests), 3, "probe must test missing, wrong and correct credentials")
                for bad in ([], {}, {"healthy": True, "version": "2.4.1"}, {**payload, "pid": True}, {**payload, "version": "1.9.0"}, {**payload, "paths": {}}):
                    payload = bad
                    self.assertNotEqual(probe().returncode, 0, bad)
                payload = {"version": "2.4.1", "pid": 123, "urls": [], "paths": {"tmp": "/fixture/tmp"}}
                accept_any = True
                self.assertNotEqual(probe().returncode, 0, "an unauthenticated server is not healthy")
                accept_any = False
                secret.chmod(0o644)
                self.assertEqual(probe().returncode, 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_client_uses_shared_v2_server_and_runtime_only_password(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = root / "opencode"
            cli.write_text('''#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "password_ok": os.environ.get("OPENCODE_PASSWORD") == "v2-fixture-only-secret", "legacy": "OPENCODE_SERVER_PASSWORD" in os.environ, "updates_disabled": os.environ.get("OPENCODE_DISABLE_AUTOUPDATE") == "1", "tui": json.loads(os.environ.get("OPENCODE_CLI_CONFIG_CONTENT", "{}"))}))
''')
            cli.chmod(0o755)
            secret = root / "password"
            secret.write_text("v2-fixture-only-secret")
            secret.chmod(0o600)
            env = {**os.environ, "AWOKI_ROOT": str(ROOT), "PATH": f"{root}:{os.environ['PATH']}",
                   "AWOKI_RUNTIME_ENV_FILE": str(root / "missing"), "AWOKI_OPENCODE_WEB_RUNTIME_PASSWORD_FILE": str(secret),
                   "OPENCODE_PASSWORD": "ambient-invalid", "OPENCODE_SERVER_PASSWORD": "ambient-invalid"}
            def run(*args, **updates):
                return subprocess.run([str(BIN / "awoki-opencode"), *args], env={**env, **updates}, text=True, capture_output=True, timeout=10)
            result = run("--session", "fixture-session")
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["argv"], ["--server", "http://127.0.0.1:4096", "--session", "fixture-session"])
            self.assertTrue(output["password_ok"])
            self.assertFalse(output["legacy"])
            self.assertTrue(output["updates_disabled"])
            self.assertEqual(output["tui"], {"mouse": False, "terminal": {"copy": "manual"}})
            custom_tui = run(OPENCODE_CLI_CONFIG_CONTENT='{"mouse":true}')
            self.assertEqual(json.loads(custom_tui.stdout)["tui"], {"mouse": True})
            self.assertNotIn(secret.read_text(), result.stdout + result.stderr)
            for option in ("--standalone", "--server", "--server=http://other"):
                self.assertEqual(run(option).returncode, 2, option)
            invalid = run(AWOKI_OPENCODE_WEB_USERNAME="legacy-admin")
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("AWOKI_OPENCODE_WEB_USERNAME=opencode", invalid.stderr)
            secret.chmod(0o644)
            self.assertEqual(run().returncode, 2)
            standalone = run(AWOKI_OPENCODE_WEB_ENABLED="0")
            self.assertEqual(standalone.returncode, 0, standalone.stderr)
            self.assertEqual(json.loads(standalone.stdout)["argv"], ["--standalone"])

    def test_auth_bootstrap_rejects_legacy_custom_username_before_writes(self):
        with tempfile.TemporaryDirectory() as td:
            result = subprocess.run([str(BIN / "prepare-opencode-web-auth")],
                                    env={**os.environ, "AWOKI_ROOT": td, "AWOKI_OPENCODE_WEB_USERNAME": "legacy-admin"},
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("AWOKI_OPENCODE_WEB_USERNAME=opencode", result.stderr)
            self.assertFalse((Path(td) / ".opencode-state").exists())

    def test_entrypoint_supervises_foreground_serve_not_service_or_legacy_web(self):
        entrypoint = (BIN / "opencode-ssh-entrypoint").read_text()
        self.assertIn('exec opencode serve --hostname 0.0.0.0 --port "$AWOKI_OPENCODE_WEB_PORT"', entrypoint)
        self.assertIn('export OPENCODE_PASSWORD', entrypoint)
        self.assertNotIn('exec opencode web', entrypoint)
        self.assertNotIn('--service', entrypoint)
        self.assertNotIn('xdg-open', entrypoint)
        self.assertIn('wait -n "$sshd_pid" "$web_pid"', entrypoint)
        self.assertIn('--expected-version "$resolved_opencode"', entrypoint)

    def test_operator_helpers_use_shared_client_and_reject_non_v2_safe_selection(self):
        makefile = (ROOT / "Makefile").read_text()
        installer = (ROOT / "install-awoki.sh").read_text()
        self.assertIn('awoki-opencode-ssh awoki-opencode debug config', makefile)
        self.assertIn('awoki-opencode-ssh awoki-opencode auth login', makefile)
        self.assertIn('awoki-opencode-ssh awoki-opencode auth login', installer)
        self.assertIn('[[ "$value" == opencode ]]', installer)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helpers = root / ".harness/bin"
            helpers.mkdir(parents=True)
            (root / "Makefile").write_text(makefile)
            for name in ("opencode-version", "recreate-opencode-runtime"):
                (helpers / name).write_bytes((BIN / name).read_bytes())
                (helpers / name).chmod(0o755)
            for name in ("awoki-compose", "awoki-dev-preflight"):
                (helpers / name).write_text("#!/bin/sh\nexit 99\n")
                (helpers / name).chmod(0o755)
            env = {**os.environ, "AWOKI_ROOT": str(root)}
            for version in ("1.19.4", "latest", "v2.4.1", "^2.4.1", "2.4.1\n", "2.04.1", "2.4.1;touch bad"):
                recreate = subprocess.run([str(helpers / "recreate-opencode-runtime"), "--opencode-safe", version], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(recreate.returncode, 2, recreate.stdout + recreate.stderr)
                self.assertIn("exact 2.x", recreate.stderr)
            build = subprocess.run(["make", "-s", "opencode-ssh-build", "OPENCODE_INSTALL_MODE=safe", "OPENCODE_SAFE_VERSION=1.19.4"], cwd=root, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(build.returncode, 2)
            self.assertIn("exact 2.x", build.stderr)

    def test_v2_global_config_points_to_persisted_user_domain_not_baked_plugin_dir(self):
        for filename in ("Dockerfile.opencode", "docker-compose.opencode.yml", "Makefile", "install-awoki.sh", ".harness/bin/opencode-ssh-entrypoint"):
            text = (ROOT / filename).read_text()
            self.assertNotIn('OPENCODE_CONFIG_DIR=/awoki/.opencode', text, filename)
            self.assertNotIn('OPENCODE_CONFIG_DIR: /awoki/.opencode', text, filename)
            self.assertIn('/home/op/.config/opencode', text, filename)

    def test_installer_mcp_setup_supplies_required_v2_name_and_persistent_global_scope(self):
        installer = (ROOT / "install-awoki.sh").read_text()
        self.assertIn('configure_opencode_mcp()', installer)
        start = installer.index('configure_opencode_mcp()')
        function = installer[start:installer.index('run_opencode_post_setup()', start)]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compose = root / "compose-fixture"
            compose.write_text('#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n')
            compose.chmod(0o755)
            for transport, expected in (("remote", ["fixture-mcp", "--global", "--url", "https://fixture.invalid/mcp"]), ("local", ["fixture-mcp", "--global", "--", "fixture-command"])):
                driver = '''prompt_yes_no() { return 1; }
prompt_value() {
case "$1" in
  'MCP server name') printf fixture-mcp ;;
  'MCP transport (local/remote)') printf '%s' "$FIXTURE_TRANSPORT" ;;
  'Remote MCP URL') printf https://fixture.invalid/mcp ;;
  'Local MCP executable') printf fixture-command ;;
  *) exit 99 ;;
esac
}
''' + function + '\nconfigure_opencode_mcp\n'
                result = subprocess.run(["bash", "-c", driver], env={**os.environ, "COMPOSE_CMD": str(compose), "COMPOSE_FILE": "fixture.yml", "FIXTURE_TRANSPORT": transport}, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = json.loads(result.stdout)
                self.assertEqual(argv[argv.index("opencode") + 1:], ["mcp", "add", *expected])

    def test_compat_materializes_prefixed_v2_version_and_matching_packages(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bin").mkdir()
            cli = root / "bin/opencode"
            cli.write_text('''#!/bin/sh
case "$*" in
  --version) echo 'opencode v2.4.1' ;;
  'serve --help') printf 'USAGE\n  opencode serve [flags]\n--hostname string\n--port integer\n' ;;
  *) printf 'USAGE\n  opencode <subcommand> [flags] [<directory>]\n--server string\n--standalone\n' ;;
esac
''')
            cli.chmod(0o755)
            # Legacy prerequisite shim: no jq result is simulated.
            jq = root / "bin/jq"
            jq.write_text("#!/bin/sh\nexit 99\n")
            jq.chmod(0o755)
            for name in ("plugin", "client"):
                package = root / f".opencode/node_modules/@opencode/{name}/package.json"
                package.parent.mkdir(parents=True)
                package.write_text(json.dumps({"version": "2.4.1"}))
            manifest = root / "runtime.json"
            initial = {"schema": 1, "install_mode": "latest", "channel_state": "latest_untested",
                       "requested_safe_version": "", "resolved_cli": "2.4.1"}
            manifest.write_text(json.dumps(initial))
            env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                   "AWOKI_ROOT": str(ROOT), "AWOKI_OPENCODE_PACKAGE_ROOT": str(root / '.opencode'),
                   "AWOKI_OPENCODE_RUNTIME_MANIFEST": str(manifest)}
            result = subprocess.run([str(BIN / "opencode-runtime-compat-check"), "--materialize"],
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(manifest.read_text())
            self.assertEqual(receipt["resolved_cli"], "2.4.1")
            self.assertEqual(receipt["resolved_plugin"], "2.4.1")
            self.assertEqual(receipt["resolved_sdk"], "2.4.1")
            self.assertTrue(receipt["serve_supported"])
            self.assertTrue(receipt["server_supported"])
            self.assertNotIn("attach_supported", receipt)
            # Startup is read-only, rejects package/CLI drift, and never treats
            # generic --help success as dedicated serve capability.
            before = manifest.read_bytes()
            verify = subprocess.run([str(BIN / "opencode-runtime-compat-check")], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertEqual(manifest.read_bytes(), before)
            original_cli = cli.read_text()
            for invalid in ("2.4.1", "opencode v1.19.4", "opencode v3.0.0", "prefix opencode v2.4.1", "opencode v2.04.1", "opencode v2.4.1 extra"):
                cli.write_text(original_cli.replace("opencode v2.4.1", invalid))
                rejected = subprocess.run([str(BIN / "opencode-runtime-compat-check"), "--materialize"], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(rejected.returncode, 2, invalid)
                self.assertEqual(manifest.read_bytes(), before)
            cli.write_text(original_cli.replace("opencode serve [flags]", "opencode <subcommand> [flags]"))
            fallback = subprocess.run([str(BIN / "opencode-runtime-compat-check"), "--materialize"], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(fallback.returncode, 2)
            self.assertIn("dedicated serve usage missing", fallback.stderr)
            cli.write_text(original_cli)
            for mutation in ({"resolved_cli": "2.4.0"}, {"install_mode": "safe", "requested_safe_version": "2.4.0", "channel_state": "operator_selected_safe"}, {"channel_state": "unreviewed"}, {"resolved_sdk": "2.4.0"}):
                manifest.write_text(json.dumps({**receipt, **mutation}))
                rejected = subprocess.run([str(BIN / "opencode-runtime-compat-check")], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(rejected.returncode, 2, mutation)
            manifest.write_text(json.dumps({**receipt, "install_mode": "safe", "requested_safe_version": "2.4.1", "channel_state": "operator_selected_safe"}))
            safe = subprocess.run([str(BIN / "opencode-runtime-compat-check")], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(safe.returncode, 0, safe.stderr)
            package.write_text(json.dumps({"version": "2.4.0"}))
            mismatch = subprocess.run([str(BIN / "opencode-runtime-compat-check")], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(mismatch.returncode, 2)


if __name__ == "__main__":
    unittest.main()
