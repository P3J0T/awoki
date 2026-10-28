from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]


class MCPDockerLauncherTests(unittest.TestCase):
    """Exercise launcher orchestration without Docker, credentials or networking."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "checkout with spaces"
        self.bindir = self.root / ".harness/bin"
        self.bindir.mkdir(parents=True)
        self.launcher = self.bindir / "mcp-docker"
        shutil.copy2(ROOT / ".harness/bin/mcp-docker", self.launcher)
        (self.root / "docker-compose.yml").write_text("services: {}\n")
        self.log = self.root / "calls.jsonl"
        self.env = {
            "PATH": str(self.bindir) + os.pathsep + os.environ["PATH"],
            "HOME": str(self.root),
            "AWOKI_ROOT": str(self.root),
            "CALL_LOG": str(self.log),
            "FAKE_MONITOR": "1",
            # These host settings must not select the standalone MCP probe path.
            "AWOKI_QDRANT_HOST_URL": "http://unrelated.invalid:9123",
            "AWOKI_QDRANT_HTTP_PORT": "9123",
            "AWOKI_QDRANT_WAIT_SERVICE": "wrong-inherited-service",
            "AWOKI_QDRANT_WAIT_COMPOSE_FILE": "wrong-inherited-compose.yml",
        }
        self.write_script("awoki-backup", """
            import sys
            assert sys.argv[1:] == ['lock-check']
        """)
        self.write_script("docker", """
            import json, os, sys
            args = sys.argv[1:]
            sessions = json.loads(os.environ.get('FAKE_SESSIONS', '[]'))
            with open(os.environ['CALL_LOG'], 'a') as log:
                log.write(json.dumps({'program': 'docker', 'args': args}) + '\\n')
            if args[:2] == ['ps', '-q']:
                assert 'label=com.docker.compose.project=test-project' in args
                assert 'label=com.docker.compose.service=awoki-mcp' in args
                print('\\n'.join(s['id'] for s in sessions))
                raise SystemExit(0)
            if args[:3] == ['inspect', '-f', '{{ .State.Status }} {{ .HostConfig.NetworkMode }}']:
                session = next(s for s in sessions if s['id'] == args[3])
                print(session.get('state', 'running') + ' ' + session['namespace'])
                raise SystemExit(0)
            if args == ['inspect', '-f', '{{ .State.Status }}', 'keeper-id']:
                print(os.environ.get('FAKE_KEEPER_STATE', 'running'))
                raise SystemExit(0)
            if args == ['inspect', '-f', '{{ .State.Status }}', 'monitor-id']:
                print('running')
                raise SystemExit(0)
            if args[:1] == ['exec']:
                assert args[2:4] == ['python3', '-c']
                if os.environ.get('FAKE_NAMESPACE_FAILURE_ALL'):
                    raise SystemExit(9)
                if os.environ.get('FAKE_NAMESPACE_EMPTY_ALL'):
                    raise SystemExit(0)
                if args[1] == 'keeper-id':
                    print('net:[100]')
                elif args[1] == 'monitor-id':
                    print(os.environ.get('FAKE_MONITOR_KERNEL_NAMESPACE', 'net:[100]'))
                else:
                    session = next(s for s in sessions if s['id'] == args[1])
                    print(session.get('kernel_namespace', 'net:[100]'))
                raise SystemExit(0)
            if args == ['image', 'inspect', 'awoki-mcp:latest']:
                raise SystemExit(0)
            if args == ['image', 'inspect', 'awoki-network-monitor:local']:
                raise SystemExit(0)
            if args == ['inspect', '-f', '{{ .HostConfig.NetworkMode }}', 'monitor-id']:
                print(os.environ.get('FAKE_MONITOR_NAMESPACE', 'container:keeper-id'))
                raise SystemExit(0)
            raise SystemExit('unexpected fake Docker call')
        """)
        self.write_script("awoki-compose", """
            import json, os, sys
            args = sys.argv[1:]
            with open(os.environ['CALL_LOG'], 'a') as log:
                log.write(json.dumps({'program': 'compose', 'args': args}) + '\\n')
            if args == ['version']:
                raise SystemExit(0)
            if args == ['--monitor-enabled']:
                print(os.environ['FAKE_MONITOR'])
                raise SystemExit(0)
            assert args[:2] == ['-f', os.path.join(os.environ['AWOKI_ROOT'], 'docker-compose.yml')]
            operation = args[2:]
            if operation == ['config', '--format', 'json']:
                print(json.dumps({'name': 'test-project'}))
            elif operation in (['ps', '-q', 'awoki-netns'], ['ps', '-a', '-q', 'awoki-netns']):
                print('keeper-id')
            elif operation == ['ps', '-a', '-q', 'awoki-netmon']:
                print('monitor-id')
            elif operation == ['run', '--rm', '-T', '--no-deps', 'awoki-mcp']:
                # A launcher must preserve the MCP client's pending input bytes.
                sys.stdout.write(sys.stdin.read())
            elif operation[0] == 'up':
                print('compose startup chatter')
            else:
                raise SystemExit('unexpected fake Compose call')
        """)
        self.write_script("wait-qdrant", """
            import json, os, sys
            with open(os.environ['CALL_LOG'], 'a') as log:
                log.write(json.dumps({
                    'program': 'wait',
                    'compose': os.environ.get('AWOKI_QDRANT_WAIT_COMPOSE_FILE'),
                    'service': os.environ.get('AWOKI_QDRANT_WAIT_SERVICE'),
                }) + '\\n')
            print('readiness helper chatter')
            if os.environ.get('FAKE_QDRANT_UNREADY'):
                print('synthetic internal Qdrant unavailable', file=sys.stderr)
                raise SystemExit(17)
        """)

    def write_script(self, name, source):
        path = self.bindir / name
        path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(source).lstrip())
        path.chmod(0o755)

    def run_launcher(self, payload=""):
        return subprocess.run(
            [str(self.launcher)], cwd=self.root, env=self.env,
            input=payload, text=True, capture_output=True, timeout=20,
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_internal_probe_matches_workload_with_monitor_enabled_or_disabled(self):
        for enabled in ("0", "1"):
            with self.subTest(monitor=enabled):
                self.log.unlink(missing_ok=True)
                self.env["FAKE_MONITOR"] = enabled
                result = self.run_launcher()
                self.assertEqual(result.returncode, 0, result.stderr)
                probes = [call for call in self.calls() if call["program"] == "wait"]
                self.assertEqual(probes, [{
                    "program": "wait",
                    "compose": str(self.root / "docker-compose.yml"),
                    "service": "awoki-mcp",
                }])

    def test_stdio_input_and_output_survive_startup_without_chatter(self):
        payload = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        result = self.run_launcher(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload)
        self.assertIn("starting MCP over stdio", result.stderr)

    def test_internal_qdrant_failure_stops_before_starting_mcp(self):
        self.env["FAKE_QDRANT_UNREADY"] = "1"
        result = self.run_launcher('{"jsonrpc":"2.0","id":1}\n')
        self.assertEqual(result.returncode, 17)
        self.assertEqual(result.stdout, "")
        self.assertIn("internal Qdrant unavailable", result.stderr)
        self.assertFalse(any(
            call["program"] == "compose" and "run" in call["args"]
            for call in self.calls()
        ))

    def test_monitor_namespace_is_ready_before_internal_probe(self):
        self.env["FAKE_MONITOR_NAMESPACE"] = "container:old-keeper-id"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        operations = []
        for call in self.calls():
            if call["program"] == "wait":
                operations.append("wait")
            elif call["program"] == "compose" and ("up" in call["args"] or "run" in call["args"]):
                operations.append(call["args"][2:])
        self.assertEqual(operations, [
            ["up", "-d", "qdrant"],
            ["up", "-d", "--wait", "--wait-timeout", "45", "awoki-netns"],
            ["up", "-d", "--wait", "--wait-timeout", "45", "--no-deps", "--force-recreate", "awoki-netmon"],
            "wait",
            ["run", "--rm", "-T", "--no-deps", "awoki-mcp"],
        ])

    def test_concurrent_matching_sessions_preserve_their_keeper(self):
        self.env["FAKE_SESSIONS"] = json.dumps([
            {"id": "first-session", "namespace": "container:keeper-id"},
            {"id": "second-session", "namespace": "container:keeper-id"},
        ])
        result = self.run_launcher("pending MCP request\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pending MCP request\n")
        updates = [call["args"][2:] for call in self.calls()
                   if call["program"] == "compose" and "up" in call["args"]]
        keeper = next(args for args in updates if args[-1] == "awoki-netns")
        self.assertIn("--no-recreate", keeper)
        monitor = next(args for args in updates if args[-1] == "awoki-netmon")
        self.assertIn("--no-deps", monitor)

    def test_stale_session_refuses_startup_without_stopping_clients(self):
        self.env["FAKE_SESSIONS"] = json.dumps([
            {"id": "current-session", "namespace": "container:keeper-id"},
            {"id": "stale-session", "namespace": "container:old-keeper"},
        ])
        result = self.run_launcher()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("workload_namespace_mismatch", result.stderr)
        self.assertIn("reconnect", result.stderr)
        self.assertFalse(any(
            set(call.get("args", [])) & {"up", "run", "stop", "kill", "rm"}
            for call in self.calls()
        ))

    def test_session_exiting_during_check_does_not_pin_keeper(self):
        self.env["FAKE_SESSIONS"] = json.dumps([
            {"id": "exiting-session", "state": "exited", "namespace": "container:old-keeper"},
        ])
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        keeper = next(call["args"] for call in self.calls()
                      if call["program"] == "compose" and "up" in call["args"]
                      and call["args"][-1] == "awoki-netns")
        self.assertNotIn("--no-recreate", keeper)

    def test_live_clients_prevent_restarting_a_stopped_keeper(self):
        self.env["FAKE_SESSIONS"] = json.dumps([
            {"id": "connected-client", "namespace": "container:keeper-id"},
        ])
        self.env["FAKE_KEEPER_STATE"] = "exited"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 2)
        self.assertIn("reconnect", result.stderr)
        self.assertFalse(any("up" in call.get("args", []) for call in self.calls()))

    def test_same_owner_id_with_different_kernel_namespace_refuses_new_session(self):
        self.env["FAKE_SESSIONS"] = json.dumps([
            {"id": "old-client", "namespace": "container:keeper-id", "kernel_namespace": "net:[99]"},
        ])
        result = self.run_launcher()
        self.assertEqual(result.returncode, 2)
        self.assertIn("workload_namespace_mismatch", result.stderr)
        self.assertIn("reconnect", result.stderr)
        self.assertFalse(any("up" in call.get("args", []) for call in self.calls()))

    def test_monitor_with_same_owner_id_but_stale_kernel_namespace_is_recreated(self):
        self.env["FAKE_MONITOR_KERNEL_NAMESPACE"] = "net:[99]"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        monitor = next(call["args"] for call in self.calls()
                       if call["program"] == "compose" and "up" in call["args"]
                       and call["args"][-1] == "awoki-netmon")
        self.assertIn("--force-recreate", monitor)

    def test_failed_or_empty_namespace_probes_cannot_compare_equal_and_start_mcp(self):
        for variable in ("FAKE_NAMESPACE_FAILURE_ALL", "FAKE_NAMESPACE_EMPTY_ALL"):
            with self.subTest(failure=variable):
                self.log.unlink(missing_ok=True)
                self.env.pop("FAKE_NAMESPACE_FAILURE_ALL", None)
                self.env.pop("FAKE_NAMESPACE_EMPTY_ALL", None)
                self.env[variable] = "1"
                result = self.run_launcher()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("could not verify", result.stderr)
                self.assertFalse(any(
                    call["program"] == "compose" and "run" in call["args"]
                    for call in self.calls()
                ))


if __name__ == "__main__":
    unittest.main()
