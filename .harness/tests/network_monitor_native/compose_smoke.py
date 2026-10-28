"""Explicit synthetic smoke for the real Compose wrapper and monitor overlays.

Uses a local image, internal data network and production-style egress bridge,
no host bind mounts, and three temporary loopback publications. Probe code only
contacts the local fixture or host loopback. It does not run the SSH launcher or read
the checkout's .env. Every removed Docker resource must bear this run's label.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
LABEL = "xyz.awoki.network-monitor-compose-test"
IMAGE = "awoki-network-monitor:local"
SERVER = '''import http.server, threading
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  body = (MARKER + ':' + str(self.server.server_port)).encode()
  self.send_response(200); self.send_header('Content-Length', str(len(body)))
  self.end_headers(); self.wfile.write(body)
 def log_message(self, *args): pass
for port in PORTS:
 server = http.server.ThreadingHTTPServer(('0.0.0.0', port), Handler)
 threading.Thread(target=server.serve_forever, daemon=True).start()
threading.Event().wait()
'''


class Smoke:
    def __init__(self, image: str, output: Path):
        self.image = image
        self.output = output.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.project = "awoki-compose-smoke-" + uuid.uuid4().hex[:12]
        self.temporary = tempfile.TemporaryDirectory(prefix=self.project + "-")
        self.root = Path(self.temporary.name)
        self.checks: list[dict] = []
        self.stage = "setup"
        self.env = {key: value for key, value in os.environ.items() if key in {
            "PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_CONFIG_HOME"}}
        self.env.update(LC_ALL="C", AWOKI_ROOT=str(self.root), AWOKI_COMPOSE_PROJECT_NAME=self.project)

    def run(self, argv, *, check=True, timeout=90):
        result = subprocess.run(list(map(str, argv)), cwd=self.root, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode:
            # The temporary project contains only controlled synthetic values.
            raise RuntimeError(f"{Path(str(argv[0])).name} failed ({result.returncode}): {result.stderr[-2000:]}")
        return result

    def docker(self, *args, **kwargs):
        return self.run(["docker", *args], **kwargs)

    def compose(self, *args, **kwargs):
        return self.run([self.root / ".harness/bin/awoki-compose", "-p", self.project,
                         "-f", self.root / "docker-compose.opencode.yml", *args], **kwargs)

    def operator(self, *args, **kwargs):
        return self.run([self.root / ".harness/bin/awoki-network-monitor", *args], **kwargs)

    def record(self, name, **details):
        result = {"name": name, "status": "passed", "details": details}
        self.checks.append(result)
        print(json.dumps(result, sort_keys=True), flush=True)

    def inspect(self, container):
        item = json.loads(self.docker("container", "inspect", container).stdout)[0]
        assert item["Config"]["Labels"].get(LABEL) == self.project, "refusing unowned container"
        return item

    def service_id(self, service):
        ids = self.compose("ps", "-a", "-q", service).stdout.split()
        assert len(ids) == 1, f"expected exactly one {service}"
        return self.inspect(ids[0])["Id"]

    def setup(self):
        self.docker("image", "inspect", self.image)
        bindir = self.root / ".harness/bin"
        bindir.mkdir(parents=True)
        for name in ("awoki-compose", "awoki-network-monitor"):
            shutil.copy2(ROOT / ".harness/bin" / name, bindir / name)
        shutil.copy2(ROOT / ".harness/backup.py", self.root / ".harness/backup.py")
        shutil.copy2(ROOT / ".harness/check_network_monitor_compose.py", self.root / ".harness")
        for name in ("docker-compose.netmon.yml", "docker-compose.opencode.netmon.yml"):
            text = (ROOT / name).read_text()
            assert text.count("image: " + IMAGE) == 2
            # This one field permits a separately tagged local production image.
            text = text.replace("image: " + IMAGE, "image: " + json.dumps(self.image))
            (self.root / name).write_text(text)
        sockets = []
        try:
            for _ in range(3):
                sock = socket.socket()
                sock.bind(("127.0.0.1", 0))
                sockets.append(sock)
            self.ports = [sock.getsockname()[1] for sock in sockets]
        finally:
            for sock in sockets:
                sock.close()
        self.env.update(AWOKI_OPENCODE_SSH_PORT=str(self.ports[0]),
                        AWOKI_OPENCODE_WEB_PORT=str(self.ports[1]), AWOKI_LAVISH_PORT=str(self.ports[2]))
        labels = {LABEL: self.project}
        networks = {"awoki-data": {"internal": True, "labels": labels},
                    "awoki-egress": {"internal": False, "labels": labels}}
        volumes = {"awoki_network_monitor_logs": {"labels": labels}}

        def fixture(ports, attached):
            source = "MARKER=" + repr(self.project) + "\nPORTS=" + repr(ports) + "\n" + SERVER
            return {"image": self.image, "pull_policy": "never", "command": ["python3", "-c", source],
                    "labels": labels, "networks": attached, "mem_limit": "128m", "pids_limit": 64,
                    "cpus": 1, "security_opt": ["no-new-privileges:true"],
                    "healthcheck": {"test": ["CMD", "python3", "-c", "import socket; socket.create_connection(('127.0.0.1'," + str(ports[0]) + "),2).close()"],
                                    "interval": "1s", "timeout": "3s", "retries": 20}}

        qdrant = fixture([6333], ["awoki-data"])
        qdrant["cap_drop"] = ["ALL"]
        app = fixture([22, *self.ports[1:]], ["awoki-data", "awoki-egress"])
        app["extra_hosts"] = ["host.docker.internal:host-gateway"]
        # Model the inherited publications that the production overlay resets.
        app["ports"] = [f"127.0.0.1:{host}:{target}" for host, target in zip(self.ports, [22, *self.ports[1:]])]
        gateway = {"image": self.image, "labels": labels, "pull_policy": "never", "mem_limit": "512m", "pids_limit": 128, "cpus": 1}
        keeper = {"image": self.image, "labels": labels, "pull_policy": "never", "mem_limit": "64m", "pids_limit": 16, "cpus": 0.25}
        base = {"name": self.project, "networks": networks, "volumes": volumes,
                "services": {"qdrant": qdrant, "awoki-opencode-ssh": app,
                             "awoki-netmon": gateway, "awoki-netns": keeper}}
        (self.root / "docker-compose.opencode.yml").write_text(json.dumps(base))
        mcp = dict(base, services={"qdrant": qdrant, "awoki-netmon": gateway, "awoki-netns": keeper,
                                  "awoki-mcp": fixture([8080], ["awoki-data", "awoki-egress"])})
        (self.root / "docker-compose.yml").write_text(json.dumps(mcp))
        self.operator("enable")
        assert (self.root / ".network-monitor/mode").read_text().strip() == "monitor"
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "40",
                     "qdrant", "awoki-netns", "awoki-netmon", "awoki-opencode-ssh")

    def probe(self, stage):
        self.stage = stage
        owner = self.service_id("awoki-netns")
        monitor = self.service_id("awoki-netmon")
        app = self.service_id("awoki-opencode-ssh")
        item = self.inspect(app)
        assert item["HostConfig"]["NetworkMode"] == "container:" + owner
        assert self.inspect(monitor)["HostConfig"]["NetworkMode"] == "container:" + owner
        assert not self.inspect(monitor)["HostConfig"].get("PortBindings")
        assert self.inspect(owner)["HostConfig"]["CapDrop"] == ["ALL"]
        assert not self.inspect(owner)["HostConfig"].get("CapAdd")
        assert not self.inspect(owner).get("Mounts")
        assert not item["HostConfig"].get("PortBindings")
        assert not item["HostConfig"]["Privileged"]
        dropped = {value.removeprefix("CAP_") for value in item["HostConfig"]["CapDrop"]}
        assert "NET_ADMIN" in dropped, "workload retained network administration"
        assert "NET_RAW" not in dropped, "monitor removed raw-socket diagnostics"
        assert not item["HostConfig"].get("CapAdd")
        raw_probe = '''import json, socket
from pathlib import Path
effective = int(next(line.split()[1] for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('CapEff:')), 16)
assert not effective & (1 << 12), 'workload unexpectedly gained NET_ADMIN'
assert effective & (1 << 13), 'monitor removed the existing NET_RAW capability'
for family, protocol in ((socket.AF_INET, socket.IPPROTO_ICMP), (socket.AF_INET6, socket.IPPROTO_ICMPV6)):
 with socket.socket(family, socket.SOCK_RAW, protocol): pass
print(json.dumps({'icmp_raw_socket': True, 'icmpv6_raw_socket': True, 'net_admin': False, 'new_capabilities': False}))
'''
        raw_diagnostics = json.loads(self.docker("exec", app, "python3", "-c", raw_probe).stdout)
        for service in (owner, monitor, app, self.service_id("qdrant")):
            inspected = self.inspect(service)
            assert not any(m.get("Type") == "bind" for m in inspected.get("Mounts", []))
        published = self.inspect(owner)["HostConfig"]["PortBindings"]
        assert len(published) == 3 and all(binding["HostIp"] == "127.0.0.1"
                                            for values in published.values() for binding in values)
        network_roles = {}
        for name in self.inspect(owner)["NetworkSettings"]["Networks"]:
            network = json.loads(self.docker("network", "inspect", name).stdout)[0]
            assert network["Labels"].get(LABEL) == self.project
            role = network["Labels"]["com.docker.compose.network"]
            network_roles[role] = network["Internal"]
        assert network_roles == {"awoki-data": True, "awoki-egress": False}
        resolve = "import socket; print(socket.gethostbyname('host.docker.internal'))"
        owner_alias = self.docker("exec", owner, "python3", "-c", resolve).stdout.strip()
        app_alias = self.docker("exec", app, "python3", "-c", resolve).stdout.strip()
        assert owner_alias and owner_alias == app_alias
        query = "import http.client; c=http.client.HTTPConnection('qdrant',6333,timeout=3); c.request('GET','/'); print(c.getresponse().read().decode())"
        assert self.docker("exec", app, "python3", "-c", query).stdout.strip() == self.project + ":6333"
        deadline = time.monotonic() + 15
        for host, target in zip(self.ports, [22, *self.ports[1:]]):
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", host, timeout=2)
                try:
                    connection.request("GET", "/")
                    response = connection.getresponse()
                    assert response.status == 200 and response.read().decode() == self.project + ":" + str(target)
                    break
                except (OSError, http.client.HTTPException) as exc:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"host loopback port {host} did not reach fixture port {target}: {type(exc).__name__}") from exc
                    time.sleep(0.1)
                finally:
                    connection.close()
        status = json.loads(self.operator("status", "--runtime", "opencode", "--json").stdout)
        assert status["workload"] == "opencode"
        self.record(stage, owner_id=owner, monitor_id=monitor, workload_id=app, host_alias=app_alias, loopback_ports=self.ports,
                    qdrant_dns=True, gateway_status_mode=status["mode"], network_roles=network_roles,
                    preserved_raw_diagnostics=raw_diagnostics)

    def replace_owner(self, stopped=False):
        old_owner = self.service_id("awoki-netns")
        if stopped:
            self.compose("stop", "awoki-opencode-ssh")
            assert not self.inspect(self.service_id("awoki-opencode-ssh"))["State"]["Running"]
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "40",
                     "--force-recreate", "--no-deps", "awoki-netns")
        new_owner = self.service_id("awoki-netns")
        assert new_owner != old_owner
        monitor = self.service_id("awoki-netmon")
        monitor_mismatch = self.inspect(monitor)["HostConfig"]["NetworkMode"] != "container:" + new_owner
        monitor_flags = ["--force-recreate"] if monitor_mismatch else []
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "40",
                     *monitor_flags, "awoki-netmon")
        app = self.service_id("awoki-opencode-ssh")  # ps -a includes the stopped case.
        # Exercise the same namespace mismatch decision used by the launcher.
        mismatch = self.inspect(app)["HostConfig"]["NetworkMode"] != "container:" + new_owner
        flags = ["--force-recreate"] if mismatch else []
        self.compose("up", "-d", "--no-build", "--pull", "never", *flags, "awoki-opencode-ssh")
        self.probe("stopped_workload_owner_replacement" if stopped else "running_workload_owner_replacement")

    def restart_owner(self):
        self.stage = "same_id_keeper_restart"
        owner = self.service_id("awoki-netns")
        monitor, app = self.service_id("awoki-netmon"), self.service_id("awoki-opencode-ssh")
        self.docker("restart", owner)
        assert self.service_id("awoki-netns") == owner
        status = json.loads(self.operator("status", "--runtime", "opencode", "--json").stdout)
        assert status["ready"] is False and status["reason"] == "namespace_owner_mismatch"
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "40",
                     "--force-recreate", "--no-deps", "awoki-netmon")
        status = json.loads(self.operator("status", "--runtime", "opencode", "--json").stdout)
        assert status["ready"] is False and status["reason"] == "workload_namespace_mismatch"
        assert self.service_id("awoki-opencode-ssh") == app
        self.record("same_id_keeper_restart_exposes_stale_monitor_and_workload")
        self.compose("up", "-d", "--no-build", "--pull", "never", "--force-recreate", "--no-deps", "awoki-opencode-ssh")
        assert self.service_id("awoki-netmon") != monitor
        assert self.service_id("awoki-opencode-ssh") != app
        self.probe("same_id_keeper_restart_recovery")

    def owner_outage(self):
        self.stage = "keeper_outage_status"
        # Stop only the verified keeper, without Compose dependency traversal.
        self.docker("stop", self.service_id("awoki-netns"))
        assert not self.inspect(self.service_id("awoki-netns"))["State"]["Running"]
        assert self.inspect(self.service_id("awoki-netmon"))["State"]["Running"]
        status = json.loads(self.operator("status", "--runtime", "opencode", "--json").stdout)
        assert status["mode"] == "infrastructure_unavailable" and status["ready"] is False
        assert status["reason"] == "namespace_owner_not_running"
        self.record("keeper_outage_status", mode=status["mode"], reason=status["reason"])
        self.replace_owner()
        self.record("keeper_outage_recovery")

    def snapshot_failure(self):
        """Persist bounded diagnostics for owned synthetic containers only."""
        directory = self.output / "failure-containers"
        directory.mkdir(exist_ok=True)
        listed = self.docker("ps", "-a", "-q", "--filter", "label=" + LABEL + "=" + self.project, check=False)
        if listed.returncode:
            (directory / "discovery.json").write_text(json.dumps({"return_code": listed.returncode, "state": "unavailable"}))
            return
        for identifier in listed.stdout.split():
            item = self.inspect(identifier)  # Verify ownership before logs/state.
            state = item["State"]
            host = item["HostConfig"]
            safe = {"stage": self.stage, "id": item["Id"], "name": item["Name"],
                    "service": item["Config"]["Labels"].get("com.docker.compose.service"),
                    "state": {key: state.get(key) for key in ("Status", "Running", "Paused", "Restarting", "ExitCode", "OOMKilled")},
                    "health": state.get("Health", {}).get("Status"),
                    "network_mode": host.get("NetworkMode"), "port_bindings": host.get("PortBindings"),
                    "cap_add": host.get("CapAdd"), "cap_drop": host.get("CapDrop"),
                    "networks": {name: {key: values.get(key) for key in ("IPAddress", "Gateway", "GlobalIPv6Address")}
                                 for name, values in item["NetworkSettings"]["Networks"].items()}}
            filename = item["Id"]
            assert len(filename) == 64 and all(char in "0123456789abcdef" for char in filename)
            (directory / (filename + ".state.json")).write_text(json.dumps(safe, indent=2, sort_keys=True) + "\n")
            logs = self.docker("logs", "--tail", "100", identifier, check=False)
            (directory / (filename + ".stdout.log")).write_text(logs.stdout[-32768:])
            (directory / (filename + ".stderr.log")).write_text(logs.stderr[-32768:])

    def cleanup(self):
        failures = []
        for kind, list_args, remove_args, field in (
            ("container", ["ps", "-a", "-q"], ["rm", "--force"], "Config"),
            ("network", ["network", "ls", "-q"], ["network", "rm"], None),
            ("volume", ["volume", "ls", "-q"], ["volume", "rm"], None),
        ):
            listed = self.docker(*list_args, "--filter", "label=" + LABEL + "=" + self.project, check=False)
            if listed.returncode:
                failures.append(kind + " discovery failed; cleanup not confirmed")
                continue
            for identifier in listed.stdout.split():
                try:
                    item = json.loads(self.docker(kind, "inspect", identifier).stdout)[0]
                    labels = (item.get(field, {}) if field else item).get("Labels", {}) or {}
                    assert labels.get(LABEL) == self.project, "refusing unowned " + kind
                    self.docker(*remove_args, identifier)
                except Exception as exc:
                    failures.append(kind + " cleanup failed: " + str(exc))
        if failures:
            raise RuntimeError("; ".join(failures))
        self.record("owned_resource_cleanup")

    def execute(self):
        try:
            self.setup()
            self.probe("initial_topology")
            denied = self.operator("disable", check=False)
            assert denied.returncode and "stop this checkout" in denied.stderr
            assert (self.root / ".network-monitor/mode").read_text().strip() == "monitor"
            wrong = self.operator("status", "--runtime", "mcp", "--json", check=False)
            assert wrong.returncode and "different runtime" in wrong.stderr
            self.record("operator_mode_and_variant_guards")
            self.replace_owner()
            self.replace_owner(stopped=True)
            self.restart_owner()
            self.owner_outage()
        except BaseException as exc:
            self.checks.append({"name": "suite_execution", "stage": self.stage, "status": "failed", "error": str(exc)})
        finally:
            if any(check["status"] == "failed" for check in self.checks):
                try:
                    self.snapshot_failure()
                except Exception as exc:
                    self.checks.append({"name": "failure_diagnostics", "status": "failed", "error": str(exc)})
            try:
                self.cleanup()
                self.operator("disable")
                assert (self.root / ".network-monitor/mode").read_text().strip() == "off"
                self.record("mode_change_after_stop")
            except Exception as exc:
                self.checks.append({"name": "cleanup_or_final_mode", "status": "failed", "error": str(exc)})
            self.temporary.cleanup()
            report = {"project": self.project, "image": self.image, "checks": self.checks,
                      "traffic_scope": {"destinations": ["local_fixture", "127.0.0.1"], "credentials": False,
                                        "image_pull_or_build": False, "host_bind_mounts": False,
                                        "egress_bridge_matches_production": True},
                      "limitations": ["Synthetic services exercise Compose and the wrapper; full SSH installer/launcher is not executed.",
                                      "Loopback port availability is checked before Compose binds; concurrent host changes can still cause a startup failure."]}
            report["status"] = "failed" if any(c["status"] == "failed" for c in self.checks) else "passed"
            (self.output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps({"status": report["status"], "report": str(self.output / "report.json")}), flush=True)
        return 1 if report["status"] == "failed" else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--output-dir", type=Path, required=True, help="New report directory")
    args = parser.parse_args()
    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupted)
    return Smoke(args.image, args.output_dir).execute()


if __name__ == "__main__":
    raise SystemExit(main())
