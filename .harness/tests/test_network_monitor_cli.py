from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))
import backup
loader = importlib.machinery.SourceFileLoader("network_monitor_cli", str(ROOT / ".harness/bin/awoki-network-monitor"))
spec = importlib.util.spec_from_loader(loader.name, loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


class NetworkMonitorCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for filename in ("docker-compose.yml", "docker-compose.opencode.yml"):
            (self.root / filename).write_text("services: {}\n")
        self.calls = []

    def invoke(self, *args, mode="off", active=False, env=None, workload="opencode", state_name="running",
               owner_state="running", owner_present=True, namespace="container:test-owner", sessions=None,
               kernel_namespaces=None):
        def fake_run(command, **kwargs):
            self.calls.append((command, kwargs))
            if "--monitor-mode" in command:
                output = mode + "\n"
            elif command[-3:] == ["config", "--format", "json"]:
                output = json.dumps({"name": "test-project"})
            elif command[:2] == ["docker", "exec"]:
                output = (kernel_namespaces or {}).get(command[2], "net:[100]") + "\n"
            elif command[:2] == ["docker", "ps"]:
                self.assertIn("label=com.docker.compose.project=test-project", command)
                if "--no-trunc" in command:
                    output = "a" * 64 if active else ""
                else:
                    service = "awoki-mcp" if workload == "mcp" else "awoki-opencode-ssh"
                    self.assertIn("label=com.docker.compose.service=" + service, command)
                    output = "\n".join((sessions or {}).keys())
            elif "ps" in command:
                output = ("test-owner\n" if owner_present else "") if command[-1] == "awoki-netns" else "test-container\n" if active else ""
            elif "inspect" in command:
                if any("com.docker.compose.project.working_dir" in arg for arg in command):
                    output = f"{state_name}\nawoki-mcp\ntest-project\n{self.root}\n"
                elif "{{.State.Status}} {{.HostConfig.NetworkMode}}" in command:
                    output = (sessions or {})[command[-1]] + "\n"
                elif any("com.docker.compose.project" in arg for arg in command):
                    output = "test-project\n"
                elif "{{.HostConfig.NetworkMode}}" in command:
                    output = namespace + "\n"
                else:
                    output = ((owner_state if command[-1] == "test-owner" else state_name)
                              if "{{.State.Status}}" in command else workload) + "\n"
            elif command[-1] == "status":
                output = json.dumps({"state": "proxy", "workload": "opencode"})
            else:
                output = ""
            return subprocess.CompletedProcess(command, 0, output, "")
        output = io.StringIO()
        with patch.object(cli, "run", side_effect=fake_run), \
                patch.object(backup.subprocess, "run", side_effect=fake_run), \
                patch.object(backup.shutil, "which", return_value="/fake/docker"), \
                patch.dict(os.environ, {"AWOKI_ROOT": str(self.root), **(env or {})}, clear=True), \
                patch("sys.argv", ["awoki-network-monitor", *args]), redirect_stdout(output):
            code = cli.main()
        return code, output.getvalue()

    def test_enable_persists_only_mode_and_checks_both_runtimes(self):
        code, text = self.invoke("enable")
        self.assertEqual(code, 0)
        path = self.root / ".network-monitor/mode"
        self.assertEqual(path.read_text(), "monitor\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len([c for c, _ in self.calls if c[-3:] == ["config", "--format", "json"]]), 2)
        self.assertEqual(len([c for c, _ in self.calls if "ps" in c]), 1)
        self.assertIn("configured", text)

    def test_active_runtime_refuses_change_without_writing_state(self):
        with self.assertRaisesRegex(ValueError, "stop this checkout"):
            self.invoke("enable", active=True)
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_same_mode_is_idempotent_while_running(self):
        self.invoke("enable", mode="monitor", active=True)
        self.assertFalse(any("ps" in c for c, _ in self.calls))
        self.assertEqual((self.root / ".network-monitor/mode").read_text(), "monitor\n")

    def test_disable_refuses_active_monitored_runtime(self):
        with self.assertRaises(ValueError):
            self.invoke("disable", mode="monitor", active=True)

    def test_paused_restarting_and_unknown_states_refuse_mode_change(self):
        for state_name in ("paused", "restarting", "removing", "unknown"):
            with self.assertRaises(ValueError):
                self.invoke("enable", active=True, state_name=state_name)
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_stopped_container_permits_mode_change(self):
        self.invoke("enable", active=True, state_name="exited")
        self.assertEqual((self.root / ".network-monitor/mode").read_text(), "monitor\n")

    def test_default_opt_out_uses_old_compose_and_checks_monitor_and_oneoff_containers(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        scripts = self.root / ".harness/bin"
        scripts.mkdir(parents=True)
        for name in ("awoki-compose", "awoki-network-monitor"):
            shutil.copy2(ROOT / ".harness/bin" / name, scripts / name)
        shutil.copy2(ROOT / ".harness/backup.py", scripts.parent / "backup.py")
        state = self.root / "containers.json"
        commands = self.root / "commands.jsonl"
        docker = bindir / "docker"
        docker.write_text(f"#!{sys.executable}\n" + '''
import json, pathlib, sys
root = pathlib.Path(__file__).resolve().parents[1]
args = sys.argv[1:]
with (root / "commands.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
rows = json.loads((root / "containers.json").read_text())
if args[:2] == ["compose", "version"]:
    print("2.23.0")
elif args[:1] == ["compose"] and args[-3:] == ["config", "--format", "json"]:
    assert not any("netmon.yml" in arg for arg in args), "older Compose cannot parse monitor overlays"
    print(json.dumps({"name": "legacy-project"}))
elif args[:2] == ["ps", "-a"]:
    assert "label=com.docker.compose.project=legacy-project" in args
    assert not any("oneoff" in arg or "service=" in arg for arg in args)
    print("\\n".join(rows))
elif args[:1] == ["inspect"]:
    row = rows[args[-1]]
    print("\\n".join([row["state"], row["service"], "legacy-project", str(root)]))
else:
    raise SystemExit("unexpected command: " + repr(args))
''')
        docker.chmod(0o700)
        environment = {"PATH": str(bindir) + ":/usr/bin:/bin", "HOME": str(self.root),
                       "AWOKI_ROOT": str(self.root), "AWOKI_NETWORK_MONITOR": "1",
                       "PYTHONNOUSERSITE": "1"}
        cases = (("awoki-netmon", "running", False), ("awoki-mcp", "paused", False),
                 ("awoki-mcp", "exited", True), (None, None, True))
        for service, status, succeeds in cases:
            with self.subTest(service=service, status=status):
                mode = self.root / ".network-monitor/mode"
                mode.unlink(missing_ok=True)
                state.write_text(json.dumps({"a" * 64: {"state": status, "service": service}} if service else {}))
                result = subprocess.run([sys.executable, str(scripts / "awoki-network-monitor"), "disable"],
                                        cwd=self.root, env=environment, text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                self.assertEqual(mode.exists(), succeeds)
                if succeeds:
                    self.assertEqual(mode.read_text(), "off\n")
        recorded = [json.loads(line) for line in commands.read_text().splitlines()]
        self.assertTrue(any(args[:2] == ["compose", "version"] for args in recorded))
        self.assertFalse(any("--short" in args for args in recorded))
        self.assertFalse(any(any("netmon.yml" in arg for arg in args) for args in recorded))

    def test_mode_change_refuses_unavailable_docker_without_saving(self):
        output = io.StringIO()
        with patch.object(cli, "run", return_value=subprocess.CompletedProcess([], 0, "monitor\n", "")), \
                patch.object(backup.shutil, "which", return_value=None), \
                patch.dict(os.environ, {"AWOKI_ROOT": str(self.root)}, clear=True), \
                patch("sys.argv", ["awoki-network-monitor", "disable"]), redirect_stdout(output):
            with self.assertRaisesRegex(ValueError, "Docker is unavailable"):
                cli.main()
        self.assertFalse((self.root / ".network-monitor/mode").exists())

    def test_mode_change_timeout_keeps_state_unwritten_and_private_output_hidden(self):
        timeout = subprocess.TimeoutExpired(["docker"], 30, output="private-output", stderr="private-error")
        with patch.object(cli, "run", return_value=subprocess.CompletedProcess([], 0, "monitor\n", "")), \
                patch.object(backup.shutil, "which", return_value="/fake/docker"), \
                patch.object(backup.subprocess, "run", side_effect=timeout) as query, \
                patch.dict(os.environ, {"AWOKI_ROOT": str(self.root)}, clear=True), \
                patch("sys.argv", ["awoki-network-monitor", "disable"]):
            with self.assertRaisesRegex(ValueError, "timed out") as error:
                cli.main()
        self.assertEqual(query.call_args.kwargs["timeout"], 30)
        self.assertNotIn("private-", str(error.exception))
        self.assertFalse((self.root / ".network-monitor/mode").exists())

    def test_status_reports_paused_and_restarting_without_exec(self):
        for state_name in ("paused", "restarting"):
            _, result = self.invoke("status", "--json", mode="monitor", active=True, state_name=state_name)
            self.assertEqual(json.loads(result)["state"], state_name)
            self.assertFalse(json.loads(result)["ready"])
        self.assertFalse(any("exec" in command for command, _ in self.calls))

    def test_state_directory_symlink_is_not_followed(self):
        destination = self.root / "elsewhere"
        destination.mkdir()
        (self.root / ".network-monitor").symlink_to(destination)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            self.invoke("enable")
        self.assertEqual(list(destination.iterdir()), [])

    def test_configuration_does_not_persist_shell_override(self):
        _, output = self.invoke("enable", env={"AWOKI_NETWORK_MONITOR": "0"})
        self.assertEqual((self.root / ".network-monitor/mode").read_text(), "monitor\n")
        self.assertIn("override", output)
        self.assertTrue(all("AWOKI_NETWORK_MONITOR" not in kw["env"]
                            for command, kw in self.calls if "--monitor-mode" in command))
        self.assertTrue(all(kw["env"]["AWOKI_NETWORK_MONITOR"] == "0"
                            for command, kw in self.calls if command[-3:] == ["config", "--format", "json"]))

    def test_status_off_never_asks_docker(self):
        _, text = self.invoke("status", "--json")
        self.assertEqual(json.loads(text), {"mode": "off", "runtime": "opencode"})
        self.assertEqual(len(self.calls), 1)

    def test_status_distinguishes_stopped_from_healthy(self):
        _, text = self.invoke("status", "--json", mode="monitor")
        self.assertEqual(json.loads(text)["state"], "stopped")

    def test_live_status_returns_runtime_json(self):
        _, text = self.invoke("status", "--json", mode="monitor", active=True)
        self.assertEqual(json.loads(text)["state"], "proxy")

    def test_other_runtime_gateway_is_not_used_for_status_or_logs(self):
        for action in ("status", "logs"):
            with self.assertRaisesRegex(ValueError, "different runtime"):
                self.invoke(action, mode="monitor", active=True, workload="mcp")
        self.assertFalse(any("exec" in command for command, _ in self.calls))

    def test_namespace_infrastructure_failure_overrides_local_relay_health(self):
        for extra, reason in (({"owner_present": False}, "namespace_owner_missing"),
                              ({"owner_state": "exited"}, "namespace_owner_not_running"),
                              ({"owner_state": "paused"}, "namespace_owner_not_running"),
                              ({"namespace": "container:old-owner"}, "namespace_owner_mismatch")):
            _, output = self.invoke("status", "--json", mode="monitor", active=True, **extra)
            result = json.loads(output)
            self.assertFalse(result["ready"])
            self.assertFalse(result["proxy_active"])
            self.assertEqual(result["mode"], "infrastructure_unavailable")
            self.assertEqual(result["reason"], reason)

    def test_json_log_follow_is_plain_argument_vector(self):
        self.invoke("logs", "--json", "--tail", "25", "--follow", mode="monitor", active=True)
        command, kwargs = self.calls[-1]
        self.assertEqual(command[-5:], ["tail", "-n", "25", "-F", "/var/log/awoki-network-monitor/activity.jsonl"])
        self.assertFalse(kwargs["capture"])

    def test_mcp_status_checks_all_concurrent_one_off_namespaces(self):
        _, output = self.invoke("status", "--runtime", "mcp", "--json", mode="monitor", active=True,
                                workload="mcp", sessions={
                                    "client-one": "running container:test-owner",
                                    "client-two": "running container:test-owner",
                                })
        result = json.loads(output)
        self.assertEqual(result["active_mcp_sessions"], 2)
        self.assertEqual(result["mismatched_mcp_sessions"], 0)
        self.assertNotIn("workload_namespace_mismatch", result.get("degraded_components", []))

    def test_stale_mcp_one_off_prevents_healthy_status(self):
        _, output = self.invoke("status", "--runtime", "mcp", "--json", mode="monitor", active=True,
                                workload="mcp", sessions={
                                    "current-client": "running container:test-owner",
                                    "stale-client": "running container:old-owner",
                                })
        result = json.loads(output)
        self.assertEqual(result["active_mcp_sessions"], 2)
        self.assertEqual(result["mismatched_mcp_sessions"], 1)
        self.assertFalse(result["ready"])
        self.assertFalse(result["proxy_active"])
        self.assertEqual(result["mode"], "infrastructure_unavailable")
        self.assertEqual(result["reason"], "workload_namespace_mismatch")

    def test_exited_mcp_one_off_does_not_degrade_status(self):
        _, output = self.invoke("status", "--runtime", "mcp", "--json", mode="monitor", active=True,
                                workload="mcp", sessions={"exiting-client": "exited container:old-owner"})
        result = json.loads(output)
        self.assertEqual(result["active_mcp_sessions"], 0)
        self.assertEqual(result["mismatched_mcp_sessions"], 0)

    def test_same_owner_id_with_different_kernel_namespace_is_mismatch(self):
        _, output = self.invoke("status", "--runtime", "mcp", "--json", mode="monitor", active=True,
                                workload="mcp", sessions={"old-client": "running container:test-owner"},
                                kernel_namespaces={"old-client": "net:[99]"})
        result = json.loads(output)
        self.assertFalse(result["ready"])
        self.assertEqual(result["reason"], "workload_namespace_mismatch")
        self.assertEqual(result["mismatched_mcp_sessions"], 1)

    def test_monitor_same_owner_id_cannot_hide_stale_kernel_namespace(self):
        _, output = self.invoke("status", "--json", mode="monitor", active=True,
                                kernel_namespaces={"test-container": "net:[99]"})
        result = json.loads(output)
        self.assertFalse(result["ready"])
        self.assertEqual(result["reason"], "namespace_owner_mismatch")

    def test_paused_mcp_session_is_explicitly_unverified(self):
        _, output = self.invoke("status", "--runtime", "mcp", "--json", mode="monitor", active=True,
                                workload="mcp", sessions={"paused-client": "paused container:test-owner"})
        result = json.loads(output)
        self.assertFalse(result["ready"])
        self.assertEqual(result["reason"], "workload_namespace_unverified")
        self.assertEqual(result["unverified_mcp_sessions"], 1)

    def test_opencode_workload_same_owner_id_with_stale_kernel_namespace(self):
        _, output = self.invoke("status", "--json", mode="monitor", active=True,
                                sessions={"opencode-app": "running container:test-owner"},
                                kernel_namespaces={"opencode-app": "net:[99]"})
        result = json.loads(output)
        self.assertFalse(result["ready"])
        self.assertEqual(result["reason"], "workload_namespace_mismatch")
        self.assertEqual(result["active_workloads"], 1)
        self.assertEqual(result["mismatched_workloads"], 1)

    def test_opencode_workload_with_current_kernel_namespace_is_verified(self):
        _, output = self.invoke("status", "--json", mode="monitor", active=True,
                                sessions={"opencode-app": "running container:test-owner"})
        result = json.loads(output)
        self.assertEqual(result["active_workloads"], 1)
        self.assertEqual(result["mismatched_workloads"], 0)
        self.assertEqual(result["unverified_workloads"], 0)

    def test_log_tail_bounds_and_off_mode(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("logs", "--tail", "10001")
        with self.assertRaisesRegex(ValueError, "off"):
            self.invoke("logs")


if __name__ == "__main__":
    unittest.main()
