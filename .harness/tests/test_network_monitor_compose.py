from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / ".harness/bin/awoki-compose"
spec = importlib.util.spec_from_file_location("monitor_compose", ROOT / ".harness/check_network_monitor_compose.py")
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


class ComposeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "checkout with spaces"
        self.root.mkdir()
        for name in ("docker-compose.netmon.yml", "docker-compose.opencode.netmon.yml"):
            shutil.copy2(ROOT / name, self.root / name)
        bindir = self.root / "bin"
        bindir.mkdir()
        docker = bindir / "docker"
        docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['FAKE_DOCKER_LOG'], 'a') as log: log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1:] == ['compose', 'version', '--short']: print(os.environ.get('FAKE_COMPOSE_VERSION', '2.34.0'))\n"
            "if sys.argv[-3:] == ['config', '--format', 'json']:\n"
            " if os.environ.get('FAKE_CONFIG_FAIL'): sys.exit(1)\n"
            " model = json.loads(os.environ['FAKE_COMPOSE_MODEL'])\n"
            " if any(arg.endswith('docker-compose.opencode.netmon.yml') for arg in sys.argv):\n"
            "  services = model['services']; services['awoki-opencode-ssh'] = services.pop('awoki-mcp'); gateway = services['awoki-netmon']; keeper = services['awoki-netns']\n"
            "  gateway['environment']['AWOKI_NETMON_WORKLOAD'] = 'opencode'; gateway['labels']['io.awoki.network_monitor.workload'] = 'opencode'\n"
            "  keeper['labels']['io.awoki.network_monitor.workload'] = 'opencode'; keeper['extra_hosts'] = {'host.docker.internal': 'host-gateway'}; keeper['ports'] = [{'host_ip': '127.0.0.1', 'target': p} for p in (22, 4096, 4387)]\n"
            " print(json.dumps(model))\n"
            "if sys.argv[-5:] == ['ps', '-a', '-q', 'awoki-netns', 'awoki-netmon'] and os.environ.get('FAKE_NETMON_ID'): print(os.environ['FAKE_NETMON_ID'])\n"
            "if sys.argv[1:3] == ['inspect', '-f']: print(os.environ.get('FAKE_NETMON_WORKLOAD', ''))\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        self.log = self.root / "docker.jsonl"
        self.env = {**os.environ, "AWOKI_ROOT": str(self.root), "PATH": str(bindir) + os.pathsep + os.environ["PATH"], "FAKE_DOCKER_LOG": str(self.log)}
        self.env.pop("AWOKI_NETWORK_MONITOR", None)
        self.env.pop("COMPOSE_FILE", None)
        self.env["FAKE_COMPOSE_MODEL"] = json.dumps(EffectiveTopologyTests().model())

    def run_wrapper(self, *args):
        return subprocess.run([str(WRAPPER), *args], cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def mode(self, text):
        (self.root / ".network-monitor").mkdir(exist_ok=True)
        (self.root / ".network-monitor/mode").write_text(text)

    def test_default_on_selects_opencode_overlay_without_persisting_state(self):
        result = self.run_wrapper("-f", "docker-compose.opencode.yml", "up", "-d", "awoki-opencode-ssh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], ["compose", "-f", "docker-compose.opencode.yml", "-f", str(self.root / "docker-compose.opencode.netmon.yml"), "up", "-d", "awoki-opencode-ssh"])
        self.assertTrue(any(call[-3:] == ["config", "--format", "json"] for call in self.calls()))
        self.assertEqual(self.run_wrapper("--monitor-mode").stdout, "monitor\n")
        self.assertEqual(self.run_wrapper("--monitor-enabled").stdout, "1\n")
        self.assertEqual(self.run_wrapper("--port-owner", "awoki-opencode-ssh").stdout, "awoki-netns\n")
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_saved_off_preserves_original_command_across_repeated_starts(self):
        self.mode("off\n")
        expected = ["compose", "-f", "docker-compose.opencode.yml", "up", "-d", "awoki-opencode-ssh"]
        for _ in range(2):
            result = self.run_wrapper(*expected[1:])
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [expected, expected])
        self.assertEqual((self.root / ".network-monitor/mode").read_text(), "off\n")

    def test_shell_off_disables_fresh_default_without_saving_opt_out(self):
        self.env["AWOKI_NETWORK_MONITOR"] = "0"
        result = self.run_wrapper("up", "-d", "awoki-mcp")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [["compose", "up", "-d", "awoki-mcp"]])
        self.assertFalse((self.root / ".network-monitor").exists())
        del self.env["AWOKI_NETWORK_MONITOR"]
        self.assertEqual(self.run_wrapper("--monitor-mode").stdout, "monitor\n")

    def test_shell_on_overrides_saved_off_without_rewriting_choice(self):
        self.mode("off\n")
        self.env["AWOKI_NETWORK_MONITOR"] = "1"
        result = self.run_wrapper("up", "-d", "awoki-mcp")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], ["compose", "-f", str(self.root / "docker-compose.yml"), "-f", str(self.root / "docker-compose.netmon.yml"), "up", "-d", "awoki-mcp"])
        self.assertEqual((self.root / ".network-monitor/mode").read_text(), "off\n")
        del self.env["AWOKI_NETWORK_MONITOR"]
        self.assertEqual(self.run_wrapper("--monitor-mode").stdout, "off\n")

    def test_persisted_mode_and_environment_override(self):
        self.mode("monitor\n")
        self.assertEqual(self.run_wrapper("--monitor-mode").stdout, "monitor\n")
        self.assertEqual(self.run_wrapper("--port-owner", "awoki-opencode-ssh").stdout, "awoki-netns\n")
        self.assertEqual(self.run_wrapper("--port-owner", "qdrant").stdout, "qdrant\n")
        self.env["AWOKI_NETWORK_MONITOR"] = "0"
        self.assertEqual(self.run_wrapper("--monitor-enabled").stdout, "0\n")
        self.assertEqual(self.run_wrapper("--port-owner", "awoki-opencode-ssh").stdout, "awoki-opencode-ssh\n")
        self.assertFalse(self.calls())

    def test_monitor_preserves_exec_payload_and_adds_overlay_before_command(self):
        self.env["AWOKI_NETWORK_MONITOR"] = "1"
        payload = 'printf "%s" "$HOME"; echo -f ignored.yml'
        result = self.run_wrapper("-p", "test", "-f", "docker-compose.opencode.yml", "exec", "awoki-opencode-ssh", "sh", "-c", payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], ["compose", "-p", "test", "-f", "docker-compose.opencode.yml", "-f", str(self.root / "docker-compose.opencode.netmon.yml"), "exec", "awoki-opencode-ssh", "sh", "-c", payload])

    def test_default_on_selects_mcp_overlay_without_persisting_state(self):
        result = self.run_wrapper("run", "--rm", "awoki-mcp")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], ["compose", "-f", str(self.root / "docker-compose.yml"), "-f", str(self.root / "docker-compose.netmon.yml"), "run", "--rm", "awoki-mcp"])
        self.assertTrue(any(call[-3:] == ["config", "--format", "json"] for call in self.calls()))
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_invalid_mode_and_compose_inputs_never_fall_back(self):
        for value in ("yes", "", "$(touch unexpected)"):
            self.env["AWOKI_NETWORK_MONITOR"] = value
            self.assertEqual(self.run_wrapper("up").returncode, 2)
        self.env["AWOKI_NETWORK_MONITOR"] = "1"
        for args in (("-f", "other.yml", "up"), ("-f", "docker-compose.yml", "-f", "extra.yml", "up"), ("-f",)):
            self.assertEqual(self.run_wrapper(*args).returncode, 2)
        self.env["COMPOSE_FILE"] = "unreviewed.yml"
        self.assertEqual(self.run_wrapper("up").returncode, 2)
        self.assertFalse(self.calls())

    def test_old_compose_cannot_silently_ignore_overlay(self):
        self.env.update(AWOKI_NETWORK_MONITOR="1", FAKE_COMPOSE_VERSION="2.23.0")
        result = self.run_wrapper("up")
        self.assertEqual(result.returncode, 2)
        self.assertIn("2.24.4", result.stderr)
        self.assertEqual(self.calls(), [["compose", "version", "--short"]])

    def test_different_variant_namespace_is_not_reconfigured(self):
        self.env.update(AWOKI_NETWORK_MONITOR="1", FAKE_NETMON_ID="other-owner", FAKE_NETMON_WORKLOAD="mcp")
        result = self.run_wrapper("-f", "docker-compose.opencode.yml", "up", "-d")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("distinct AWOKI_COMPOSE_PROJECT_NAME", result.stderr)
        self.assertFalse(any("up" in call for call in self.calls()))

    def test_same_variant_namespace_can_be_restarted(self):
        self.env.update(AWOKI_NETWORK_MONITOR="1", FAKE_NETMON_ID="current-owner", FAKE_NETMON_WORKLOAD="opencode")
        result = self.run_wrapper("-f", "docker-compose.opencode.yml", "restart", "awoki-opencode-ssh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1][-2:], ["restart", "awoki-opencode-ssh"])

    def test_invalid_or_symlinked_persisted_mode_is_rejected(self):
        for value in ("", "\n", "monitor\noff\n", "unknown\n"):
            with self.subTest(value=value):
                self.mode(value)
                self.assertEqual(self.run_wrapper("up", "-d").returncode, 2)
        mode_path = self.root / ".network-monitor/mode"
        mode_path.unlink()
        mode_path.symlink_to(self.root / "docker-compose.netmon.yml")
        self.assertEqual(self.run_wrapper("--monitor-mode").returncode, 2)
        self.assertFalse(self.calls())

    def test_dangling_symlink_or_oversized_mode_never_uses_default(self):
        self.mode("x" * 65)
        self.assertEqual(self.run_wrapper("--monitor-mode").returncode, 2)
        mode_path = self.root / ".network-monitor/mode"
        mode_path.unlink()
        mode_path.symlink_to(self.root / "missing")
        self.assertEqual(self.run_wrapper("--monitor-mode").returncode, 2)

    def test_invalid_or_failed_merged_model_stops_before_mutation(self):
        self.env["AWOKI_NETWORK_MONITOR"] = "1"
        model = EffectiveTopologyTests().model()
        model["services"]["awoki-mcp"]["networks"] = {"awoki-egress": {}}
        self.env["FAKE_COMPOSE_MODEL"] = json.dumps(model)
        self.assertNotEqual(self.run_wrapper("up", "-d").returncode, 0)
        self.env["FAKE_COMPOSE_MODEL"] = json.dumps(EffectiveTopologyTests().model())
        self.env["FAKE_CONFIG_FAIL"] = "1"
        self.assertNotEqual(self.run_wrapper("up", "-d").returncode, 0)
        self.assertFalse(any("up" in call for call in self.calls()))


class EffectiveTopologyTests(unittest.TestCase):
    def model(self):
        return {
            "networks": {"awoki-data": {"internal": True}, "awoki-egress": {}},
            "services": {
                "qdrant": {"networks": {"awoki-data": {}}},
                "awoki-mcp": {"network_mode": "service:awoki-netns", "cap_drop": ["NET_ADMIN"], "depends_on": {"awoki-netmon": {"condition": "service_healthy", "restart": True}, "awoki-netns": {"condition": "service_started", "restart": True}}},
                "awoki-netns": {
                    "networks": {"awoki-data": {}, "awoki-egress": {}},
                    "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
                    "sysctls": {"net.netfilter.nf_conntrack_acct": "1"},
                    "command": ["python3", "-c", "import signal, sys; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); signal.pause()"],
                    "labels": {"io.awoki.network_monitor.workload": "mcp"},
                },
                "awoki-netmon": {
                    "network_mode": "service:awoki-netns",
                    "depends_on": {"awoki-netns": {"condition": "service_started", "restart": True}},
                    "cap_drop": ["ALL"], "cap_add": ["NET_ADMIN", "NET_RAW", "SETUID", "SETGID", "KILL"],
                    "security_opt": ["no-new-privileges:true"],
                    "logging": {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}},
                    "environment": {"AWOKI_NETMON_WORKLOAD": "mcp"},
                    "labels": {"io.awoki.network_monitor.workload": "mcp"},
                    "healthcheck": {"test": ["CMD", "python3", "/opt/awoki-netmon/gateway.py", "health"]},
                    "volumes": [{"type": "volume", "source": "monitor_logs", "target": "/var/log/awoki-network-monitor"}],
                },
            },
        }

    def test_accepts_monitor_topology(self):
        validator.validate_model(self.model(), "awoki-mcp")

    def test_preserves_a_stricter_workload_capability_policy(self):
        for inherited_drop in ("NET_RAW", "ALL"):
            with self.subTest(inherited_drop=inherited_drop):
                model = self.model()
                model["services"]["awoki-mcp"]["cap_drop"].append(inherited_drop)
                validator.validate_model(model, "awoki-mcp")

    def test_rejects_bypass_privileges_and_log_exposure(self):
        changes = [
            ("awoki-mcp", "networks", {"awoki-egress": {}}),
            ("awoki-mcp", "ports", [{"target": 22}]),
            ("awoki-mcp", "cap_drop", []),
            ("awoki-mcp", "cap_add", ["NET_ADMIN"]),
            ("awoki-mcp", "volumes", [{"source": "monitor_logs"}]),
            ("awoki-netmon", "privileged", True),
            ("awoki-netmon", "network_mode", "host"),
            ("awoki-netmon", "devices", ["/dev/net/tun"]),
            ("awoki-netmon", "security_opt", []),
            ("awoki-netns", "sysctls", {}),
            ("awoki-netns", "cap_add", ["NET_ADMIN"]),
            ("awoki-netns", "volumes", [{"type": "bind", "source": "/tmp", "target": "/tmp"}]),
            ("awoki-netmon", "networks", {"awoki-egress": {}}),
            ("awoki-mcp", "network_mode", "service:awoki-netmon"),
            ("awoki-netmon", "logging", {}),
            ("awoki-netmon", "volumes", [{"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}]),
        ]
        for service, field, value in changes:
            with self.subTest(service=service, field=field):
                model = copy.deepcopy(self.model())
                model["services"][service][field] = value
                with self.assertRaises(ValueError):
                    validator.validate_model(model, "awoki-mcp")

    def test_opencode_ports_must_belong_to_owner_and_stay_loopback(self):
        model = self.model()
        model["services"]["awoki-opencode-ssh"] = model["services"].pop("awoki-mcp")
        gateway = model["services"]["awoki-netmon"]
        gateway["environment"]["AWOKI_NETMON_WORKLOAD"] = "opencode"
        gateway["labels"]["io.awoki.network_monitor.workload"] = "opencode"
        keeper = model["services"]["awoki-netns"]
        keeper["labels"]["io.awoki.network_monitor.workload"] = "opencode"
        keeper["extra_hosts"] = {"host.docker.internal": "host-gateway"}
        keeper["ports"] = [{"host_ip": "127.0.0.1", "target": p} for p in (22, 4096, 4387)]
        validator.validate_model(model, "awoki-opencode-ssh")
        keeper["ports"][0]["host_ip"] = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "loopback"):
            validator.validate_model(model, "awoki-opencode-ssh")


if __name__ == "__main__":
    unittest.main()
