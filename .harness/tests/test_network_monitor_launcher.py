"""Execute the real launcher against bounded, credential-free Docker fixtures."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class OpenCodeNamespaceLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "fixture with spaces"
        self.bin = self.root / ".harness/bin"
        self.bin.mkdir(parents=True)
        for name in ("workspace/projects", ".harness/index", ".harness/artifacts", ".harness/state",
                     ".awoki-global", "data/qdrant/collections"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / ".harness/state/layout_initialized.json").write_text(json.dumps({"runtime_instance_id": "a" * 32}))
        self.launcher = self.bin / "run-opencode-ssh"
        shutil.copy2(ROOT / ".harness/bin/run-opencode-ssh", self.launcher)
        self.log = self.root / "calls.jsonl"
        self.containers = {
            "keeper": {"namespace": "net:[200]", "state": "running", "mode": "fixture-network"},
            "monitor": {"namespace": "net:[200]", "state": "running", "mode": "container:keeper"},
            "workload": {"namespace": "net:[200]", "state": "running", "mode": "container:keeper"},
        }
        fake = '''#!/usr/bin/env python3
import json, os, pathlib, sys
program = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['FIXTURE_LOG'], 'a') as stream:
    stream.write(json.dumps([program, *args]) + '\\n')
containers = json.loads(os.environ['FIXTURE_CONTAINERS'])
if program == 'awoki-compose':
    if args == ['--monitor-enabled']: print(os.environ['FIXTURE_MONITOR'])
    elif 'ps' in args:
        print({'awoki-netns':'keeper','awoki-netmon':'monitor','awoki-opencode-ssh':'workload'}[args[-1]])
elif program == 'docker':
    if args[0] == 'inspect':
        row = containers[args[-1]]
        if row.get('inspect_error'): sys.exit(1)
        if 'NetworkMode' in args[2]: print(row['mode'])
        elif 'State.Status' in args[2]: print(row['state'])
        else: sys.exit(2)
    elif args[0] == 'exec':
        row = containers[args[1]]
        if row.get('exec_error'): sys.exit(1)
        print(row['namespace'])
    else: sys.exit(2)
elif program == 'reconcile-opencode-port-owner': print('free')
elif program == 'opencode-ssh-public-key': print('ssh-ed25519 synthetic-fixture-only')
'''
        for name in ("docker", "awoki-compose", "nc", "awoki-backup", "opencode-ssh-public-key",
                     "reconcile-opencode-runtime", "prepare-qdrant-storage", "reconcile-opencode-port-owner",
                     "wait-qdrant", "verify-opencode-ssh-client"):
            path = self.bin / name
            path.write_text(fake)
            path.chmod(0o755)
        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "HOME": str(self.root),
            "AWOKI_ROOT": str(self.root), "AWOKI_OPENCODE_WEB_ENABLED": "0", "FIXTURE_MONITOR": "1",
            "FIXTURE_LOG": str(self.log), "LANG": "C.UTF-8",
        }

    def run_launcher(self):
        self.env["FIXTURE_CONTAINERS"] = json.dumps(self.containers)
        return subprocess.run([str(self.launcher)], cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=15)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def up(self, service):
        return [row for row in self.calls() if row[0] == "awoki-compose" and "up" in row and row[-1] == service]

    def test_matching_kernel_namespace_preserves_containers(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        for service in ("awoki-netmon", "awoki-opencode-ssh"):
            self.assertEqual(len(self.up(service)), 1)
            self.assertNotIn("--force-recreate", self.up(service)[0])
        self.assertEqual({row[2] for row in self.calls() if row[:2] == ["docker", "exec"]},
                         {"keeper", "monitor", "workload"})

    def test_same_id_keeper_restart_recreates_both_stale_containers(self):
        self.containers["monitor"]["namespace"] = "net:[100]"
        self.containers["workload"]["namespace"] = "net:[100]"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        for service in ("awoki-netmon", "awoki-opencode-ssh"):
            self.assertIn("--force-recreate", self.up(service)[0])

    def test_only_stale_workload_is_recreated(self):
        self.containers["workload"]["namespace"] = "net:[100]"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--force-recreate", self.up("awoki-netmon")[0])
        self.assertIn("--force-recreate", self.up("awoki-opencode-ssh")[0])

    def test_changed_keeper_id_recreates_without_reading_old_namespace(self):
        for name in ("monitor", "workload"):
            self.containers[name].update(mode="container:old-keeper", exec_error=True)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        for service in ("awoki-netmon", "awoki-opencode-ssh"):
            self.assertIn("--force-recreate", self.up(service)[0])
        self.assertFalse(any(row[:2] == ["docker", "exec"] for row in self.calls()))

    def test_stopped_containers_are_started_without_namespace_exec(self):
        for name in ("monitor", "workload"):
            self.containers[name].update(state="created", exec_error=True)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        for service in ("awoki-netmon", "awoki-opencode-ssh"):
            self.assertNotIn("--force-recreate", self.up(service)[0])
        self.assertFalse(any(row[:2] == ["docker", "exec"] for row in self.calls()))

    def test_unreadable_running_namespace_stops_startup(self):
        self.containers["monitor"]["exec_error"] = True
        result = self.run_launcher()
        self.assertEqual(result.returncode, 3)
        self.assertIn("could not verify", result.stderr)
        self.assertFalse(self.up("awoki-netmon"))
        self.assertFalse(self.up("awoki-opencode-ssh"))

    def test_malformed_keeper_namespace_stops_startup(self):
        self.containers["keeper"]["namespace"] = "unexpected"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 3)
        self.assertIn("could not verify", result.stderr)
        self.assertFalse(self.up("awoki-netmon"))

    def test_inspect_failure_cannot_be_treated_as_matching(self):
        self.containers["monitor"]["inspect_error"] = True
        result = self.run_launcher()
        self.assertEqual(result.returncode, 3)
        self.assertIn("could not inspect", result.stderr)
        self.assertFalse(self.up("awoki-netmon"))

    def test_monitor_off_does_not_inspect_or_recreate_namespace(self):
        self.env["FIXTURE_MONITOR"] = "0"
        self.containers["keeper"]["exec_error"] = True
        self.containers["monitor"]["inspect_error"] = True
        self.containers["workload"]["mode"] = "fixture-default-network"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.up("awoki-netmon"))
        self.assertFalse(self.up("awoki-netns"))
        self.assertNotIn("--force-recreate", self.up("awoki-opencode-ssh")[0])
        self.assertFalse(any(row[:2] == ["docker", "exec"] for row in self.calls()))


if __name__ == "__main__":
    unittest.main()
