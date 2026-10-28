"""Run the production gateway in a uniquely owned, internal Docker test network.

This driver never builds/pulls images, publishes ports, mounts the Docker socket,
loads Awoki credentials, or contacts a public test endpoint. Run explicitly.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from client_probes import CANARY

HERE = Path(__file__).resolve().parent
LABEL = "xyz.awoki.network-monitor-test"
LOG_LIMIT = 262144
LOG_BACKUPS = 2


class ContainerExited(RuntimeError):
    """A terminal startup failure which a readiness poll cannot repair."""


class Driver:
    def __init__(self, image: str, output: Path, ipv6=False, ech_fixture: Path | None = None):
        self.image = image
        self.output = output.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.run_id = "awoki-netmon-test-" + uuid.uuid4().hex[:12]
        self.network = self.run_id
        self.namespace_owner = self.run_id + "-netns"
        self.gateway = self.run_id + "-gateway"
        self.backend = self.run_id + "-fixture"
        self.containers: list[str] = []
        self.client_owners: dict[str, str] = {}
        self.network_created = False
        self.accounting_configured = False
        self.ipv6 = ipv6
        self.ech_fixture = ech_fixture.resolve() if ech_fixture else None
        self.backend_ipv6 = None
        self.tls_dir = tempfile.TemporaryDirectory(prefix=self.run_id + "-tls-")
        self.checks: list[dict] = []
        self.clients: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat()
        # Docker connection/context settings are retained; provider credentials,
        # repository loader/interpreter overrides and proxy settings are not.
        self.env = {name: value for name, value in os.environ.items() if name in {
            "PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_CONFIG_HOME"}}
        self.env["LC_ALL"] = "C"

    def command(self, args, timeout=30, check=True):
        result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, env=self.env, stdin=subprocess.DEVNULL)
        if check and result.returncode:
            raise RuntimeError(f"{args[0]} {args[1] if len(args) > 1 else ''} failed "
                               f"({result.returncode}): {result.stderr[-4000:]}")
        return result

    def docker(self, *args, timeout=30, check=True):
        return self.command(["docker", *map(str, args)], timeout=timeout, check=check)

    def add(self, name, status, details=None, error=None):
        check = {"name": name, "status": status}
        if details is not None:
            check["details"] = details
        if error is not None:
            check["error"] = str(error)
        self.checks.append(check)
        print(json.dumps(check, sort_keys=True), flush=True)

    def check(self, name, operation):
        try:
            self.add(name, "passed", operation())
        except Exception as exc:
            self.add(name, "failed", error=f"{type(exc).__name__}: {exc}")

    def wait(self, description, predicate, seconds=20):
        deadline = time.monotonic() + seconds
        last_error = None
        while time.monotonic() < deadline:
            try:
                result = predicate()
                if result:
                    return result
            except ContainerExited:
                raise
            except Exception as exc:
                last_error = str(exc)
            time.sleep(0.25)
        raise RuntimeError(f"Timed out waiting for {description}; last error: {last_error}")

    def inspect(self, name, kind="container"):
        return json.loads(self.docker(kind, "inspect", name).stdout)[0]

    def container_diagnostics(self, name, stage="failure"):
        """Capture only owned synthetic test state/logs, never image env/config."""
        inspected = self.docker("container", "inspect", name, check=False)
        directory = self.output / (stage + "-containers")
        directory.mkdir(exist_ok=True)
        if inspected.returncode:
            (directory / (name + ".inspect-error.txt")).write_text(inspected.stderr[-4000:])
            return {"name": name, "available": False}
        item = json.loads(inspected.stdout)[0]
        assert (item.get("Config", {}).get("Labels") or {}).get(LABEL) == self.run_id, \
            "refused diagnostics for unowned container"
        logs = self.docker("logs", "--tail", "200", name, check=False)
        state = {"name": name, "id": item.get("Id"), "image": item.get("Config", {}).get("Image"),
                 "state": item.get("State"), "network_mode": item.get("HostConfig", {}).get("NetworkMode"),
                 "cap_add": item.get("HostConfig", {}).get("CapAdd"),
                 "cap_drop": item.get("HostConfig", {}).get("CapDrop"),
                 "log_command_exit_code": logs.returncode}
        (directory / (name + ".state.json")).write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        (directory / (name + ".stdout.log")).write_text(logs.stdout)
        (directory / (name + ".stderr.log")).write_text(logs.stderr)
        return state

    def require_running(self, name):
        state = self.inspect(name)["State"]
        if not state.get("Running"):
            self.container_diagnostics(name, "startup")
            logs = self.docker("logs", "--tail", "30", name, check=False)
            raise ContainerExited(f"{name} exited: status={state.get('Status')} exit_code={state.get('ExitCode')} "
                                  f"oom_killed={state.get('OOMKilled')} error={state.get('Error')!r}; "
                                  f"stdout={logs.stdout[-2000:]!r}; stderr={logs.stderr[-4000:]!r}")

    def fixture_ready(self):
        self.require_running(self.backend)
        logs = self.docker("logs", "--tail", "30", self.backend, check=False)
        if '"status": "ready"' in logs.stdout + logs.stderr:
            return True
        # wait() records this bounded diagnostic for a final timeout explanation.
        raise RuntimeError(f"fixture still running without ready marker; stdout={logs.stdout[-1000:]!r}; "
                           f"stderr={logs.stderr[-3000:]!r}")

    def gateway_healthy(self, gateway=None):
        gateway = gateway or self.gateway
        self.require_running(gateway)
        return self.docker("exec", gateway, "python3", "/opt/awoki-netmon/gateway.py",
                           "health", check=False).returncode == 0

    def gateway_status(self, gateway=None):
        result = self.docker("exec", gateway or self.gateway, "python3", "/opt/awoki-netmon/gateway.py", "status", check=False)
        if result.returncode:
            raise RuntimeError("gateway status unavailable: " + result.stderr[-1000:])
        return json.loads(result.stdout)

    def create_cert(self):
        config = Path(self.tls_dir.name) / "openssl.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                          "[dn]\nCN=fixture.test\n[ext]\nsubjectAltName=DNS:fixture.test,DNS:*.fixture.test\n"
                          "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,digitalSignature,keyCertSign,keyEncipherment\n")
        self.command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                      "-config", str(config), "-keyout", self.tls_dir.name + "/key.pem",
                      "-out", self.tls_dir.name + "/cert.pem"], timeout=30)
        # Docker Desktop may retain the host UID when copying. This random,
        # one-run fixture key lives inside a private 0700 temp directory and is
        # copied only into the disposable backend, which drops DAC_OVERRIDE.
        (Path(self.tls_dir.name) / "key.pem").chmod(0o644)
        return {"type": "ephemeral_self_signed_fixture", "real_credentials": False,
                "certificate_sha256": hashlib.sha256((Path(self.tls_dir.name) / "cert.pem").read_bytes()).hexdigest()}

    def run_container(self, name, *args, command, gateway=False, copies=(), entrypoint="python3"):
        common = ["create", "--pull=never", "--name", name,
                  "--label", LABEL + "=" + self.run_id, "--memory", "512m" if gateway else "256m",
                  "--cpus", "1", "--pids-limit", "128", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges:true", "--log-opt", "max-size=1m",
                  "--log-opt", "max-file=2", "--entrypoint", entrypoint]
        # Track before launch: cleanup only removes it after a matching label.
        self.containers.append(name)
        self.docker(*common, *args, self.image, *command)
        # Docker Desktop need not share the host checkout/TMPDIR. Only explicit
        # synthetic files enter this disposable container's writable layer.
        for source, destination in copies:
            self.docker("cp", str(source), name + ":" + destination)
        self.docker("start", name)

    def run_namespace_owner(self, name, accounting=False):
        command = ["-c", "import signal,sys;signal.signal(signal.SIGTERM,lambda *_:sys.exit(0));signal.pause()"]
        args = ["--network", self.network]
        if accounting:
            args += ["--sysctl", "net.netfilter.nf_conntrack_acct=1"]
        try:
            self.run_container(name, *args, command=command)
            if accounting:
                self.accounting_configured = True
                self.add("conntrack_accounting_configuration", "passed", {"requested": True, "owner": name})
        except RuntimeError as exc:
            error = str(exc).lower()
            if not accounting or "nf_conntrack_acct" not in error or not any(reason in error for reason in
                    ("not allowed", "not permitted", "permission denied", "no such file", "cannot stat",
                     "invalid argument", "unsupported", "not supported")):
                raise
            probe = self.docker("container", "inspect", name, check=False)
            if not probe.returncode:
                item = json.loads(probe.stdout)[0]
                assert (item.get("Config", {}).get("Labels") or {}).get(LABEL) == self.run_id
                self.docker("rm", "--force", name)
            self.add("conntrack_accounting_configuration", "skipped", {
                "reason": "Docker/kernel does not permit this namespace's conntrack accounting sysctl",
                "diagnostic": str(exc)[-1500:]})
            self.run_container(name, "--network", self.network, command=command)
        self.require_running(name)
        item = self.inspect(name)
        assert item["HostConfig"]["CapDrop"] == ["ALL"] and not item["HostConfig"].get("CapAdd")

    def setup(self):
        inspected = self.inspect(self.image, "image")
        self.add("local_image_available", "passed", {"image": self.image, "id": inspected["Id"]})
        self.add("ephemeral_fixture_certificate", "passed", self.create_cert())
        network_args = ["--internal", "--label", LABEL + "=" + self.run_id]
        if self.ipv6:
            random_prefix = uuid.uuid4().hex
            self.ipv6_subnet = f"fd42:{random_prefix[:4]}:{random_prefix[4:8]}:{random_prefix[8:12]}::/64"
            network_args.extend(["--ipv6", "--subnet", self.ipv6_subnet])
        self.docker("network", "create", *network_args, self.network)
        self.network_created = True
        self.run_container(self.backend, "--network", self.network, "--cap-add", "NET_BIND_SERVICE",
                           command=["/fixture_server.py", "--cert", "/fixture-cert.pem",
                                    "--key", "/fixture-key.pem"] + (["--ipv6"] if self.ipv6 else []),
                           copies=[(HERE / "fixture_server.py", "/fixture_server.py"),
                                   (Path(self.tls_dir.name) / "cert.pem", "/fixture-cert.pem"),
                                   (Path(self.tls_dir.name) / "key.pem", "/fixture-key.pem")])
        self.backend_ip = self.inspect(self.backend)["NetworkSettings"]["Networks"][self.network]["IPAddress"]
        if self.ipv6:
            self.backend_ipv6 = self.inspect(self.backend)["NetworkSettings"]["Networks"][self.network]["GlobalIPv6Address"]
            assert self.backend_ipv6, "requested IPv6 fixture has no IPv6 address"
            self.backend_ipv6 = str(ipaddress.ip_address(self.backend_ipv6))
        self.wait("fixture listeners", self.fixture_ready)
        self.run_namespace_owner(self.namespace_owner, accounting=True)
        gateway_args = ["--network", "container:" + self.namespace_owner, "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
                        "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "KILL",
                        "--env", "AWOKI_NETMON_WORKLOAD=native-synthetic-test",
                        "--env", f"AWOKI_NETMON_LOG_MAX_BYTES={LOG_LIMIT}",
                        "--env", f"AWOKI_NETMON_LOG_BACKUPS={LOG_BACKUPS}",
                        "--env", "AWOKI_NETMON_RESTART_DELAY=15"]
        self.run_container(self.gateway, *gateway_args,
                           command=["/opt/awoki-netmon/gateway.py", "run"], gateway=True)
        self.wait("gateway health", self.gateway_healthy)
        status = self.gateway_status()
        self.add("gateway_ready", "passed", status)
        assert int(status.get("sing_box_pid") or 0) > 0 and status.get("proxy_active"), \
            "gateway is degraded; relay execution was not tested"
        if self.ipv6:
            assert status.get("ipv4_proxy_active") and status.get("ipv6_proxy_active"), \
                "dualstack requested but both redirect families are not active"
        network = self.inspect(self.network, "network")
        assert network["Internal"] is True
        for name in (self.backend, self.namespace_owner):
            item = self.inspect(name)
            assert set(item["NetworkSettings"]["Networks"]) == {self.network}
            assert not item["HostConfig"]["Privileged"]
            assert not item["HostConfig"].get("PortBindings")
            assert all("docker.sock" not in str(m) for m in item.get("Mounts", []))
        monitor = self.inspect(self.gateway)
        assert monitor["HostConfig"]["NetworkMode"] in {
            "container:" + self.namespace_owner, "container:" + self.inspect(self.namespace_owner)["Id"]}
        assert not monitor["HostConfig"].get("Sysctls")
        assert not monitor["HostConfig"]["Privileged"] and not monitor["HostConfig"].get("PortBindings")
        assert all("docker.sock" not in str(m) for m in monitor.get("Mounts", []))
        self.add("isolated_internal_topology", "passed", {"network": self.network,
                 "backend_ip": self.backend_ip, "published_ports": [], "public_networks": [],
                 "backend_ipv6": self.backend_ipv6, "docker_socket_mounted": False,
                 "namespace_owner": self.namespace_owner, "monitor": self.gateway,
                 "max_container_memory_mb": 512, "cpus_each": 1})

    def start_client(self, phase, start_delay=0, gateway=None):
        name = self.run_id + "-client-" + phase
        gateway = gateway or self.namespace_owner
        self.client_owners[name] = gateway
        self.run_container(name, "--network", "container:" + gateway,
                           command=["/client_probes.py", "--backend", self.backend_ip,
                                    "--cert", "/fixture-cert.pem", "--phase", phase,
                                    "--start-delay", str(start_delay)] +
                                   (["--backend-v6", self.backend_ipv6] if self.backend_ipv6 else []),
                           copies=[(HERE / "client_probes.py", "/client_probes.py"),
                                   (Path(self.tls_dir.name) / "cert.pem", "/fixture-cert.pem")])
        return name

    def collect_client(self, phase, name):
        result = self.docker("wait", name, timeout=180)
        raw = self.docker("logs", name).stdout
        (self.output / (phase + "-client.json")).write_text(raw)
        try:
            report = json.loads(raw)
        except ValueError as exc:
            stderr = self.docker("logs", name).stderr
            raise RuntimeError("client did not produce JSON: " + stderr[-3000:]) from exc
        report["phase"] = phase
        self.clients.append(report)
        for check in report["checks"]:
            self.add(phase + "." + check["name"], check["status"], check.get("details"), check.get("error"))
        item = self.inspect(name)
        assert item["HostConfig"]["CapDrop"] == ["ALL"] and not item["HostConfig"].get("CapAdd")
        owner = self.client_owners[name]
        assert item["HostConfig"]["NetworkMode"] == "container:" + owner or \
            item["HostConfig"]["NetworkMode"] == "container:" + self.inspect(owner)["Id"]
        assert int(result.stdout.strip()) == (1 if any(c["status"] == "failed" for c in report["checks"]) else 0)
        return report

    def client(self, phase, gateway=None):
        return self.collect_client(phase, self.start_client(phase, gateway=gateway))

    def health_listener(self):
        # Run before any fixture traffic: every attempted destination is payload
        # only, so any observed fixture connection here is an unwanted dial.
        name = self.run_id + "-health"
        self.client_owners[name] = self.namespace_owner
        self.run_container(name, "--network", "container:" + self.namespace_owner,
                           command=["/health_probes.py", "--backend", self.backend_ip] +
                                   (["--backend-v6", self.backend_ipv6] if self.backend_ipv6 else []),
                           copies=[(HERE / "health_probes.py", "/health_probes.py")])
        report = self.collect_client("health-fixed-target", name)
        assert all(check["status"] == "passed" for check in report["checks"]), "health listener contract failed"
        time.sleep(1)
        directory = self.snapshot("health-fixed-target")
        rows = self.events(directory)
        self.verify_connection_paths(report["connections"], rows, "health.all_local_clients_visible")
        fixture_addresses = {self.backend_ip, self.backend_ipv6} - {None}
        assert not any(row.get("destination_ip") in fixture_addresses for row in rows), \
            "health request unexpectedly dialed a fixture destination"
        status = self.gateway_status()
        assert status["counts"]["ignored_control_events"] == 0
        assert status["relay_healthy"] and status["ipv4_proxy_active"]
        if self.ipv6:
            assert status["ipv6_proxy_active"]
        self.add("health.no_general_proxy_destination", "passed", {
            "fixture_destinations_observed": 0, "client_connections_logged": len(report["connections"]),
            "ignored_control_events": 0, "normal_relay_still_healthy": True})
        return directory

    def health_server(self):
        name = self.run_id + "-health-server"
        self.run_container(name, "--network", "none", command=["/health_server_probes.py"],
                           copies=[(HERE / "health_server_probes.py", "/health_server_probes.py")])
        result = self.docker("wait", name, timeout=45)
        raw = self.docker("logs", name).stdout
        (self.output / "health-server-client.json").write_text(raw)
        report = json.loads(raw)
        for check in report["checks"]:
            self.add("health-server." + check["name"], check["status"], check.get("details"), check.get("error"))
        item = self.inspect(name)
        assert item["HostConfig"]["NetworkMode"] == "none"
        assert item["HostConfig"]["CapDrop"] == ["ALL"] and not item["HostConfig"].get("CapAdd")
        assert int(result.stdout.strip()) == 0, "bounded health server checks failed"
        return {"network": "none", "checks": len(report["checks"])}

    def loopback(self):
        name = self.run_id + "-loopback"
        self.client_owners[name] = self.namespace_owner
        self.run_container(name, "--network", "container:" + self.namespace_owner,
                           command=["/loopback_probes.py"] + (["--ipv6"] if self.ipv6 else []),
                           copies=[(HERE / "loopback_probes.py", "/loopback_probes.py")])
        report = self.collect_client("loopback", name)
        assert all(check["status"] == "passed" for check in report["checks"]), "loopback exchange failed"
        time.sleep(1)
        directory = self.snapshot("loopback")
        self.verify_connection_paths(report["connections"], self.events(directory), "loopback.metadata_paths")
        return directory

    def encrypted_ech(self):
        if self.ech_fixture is None:
            self.add("real_ech_encrypted_session", "skipped", {
                "reason": "Pass --ech-fixture with the locally compiled Go fixture to test real accepted ECH"})
            return []
        assert self.ech_fixture.is_file(), "ECH fixture binary is missing"
        backend = self.run_id + "-ech-fixture"
        self.run_container(backend, "--network", self.network, "--cap-add", "NET_BIND_SERVICE",
                           command=["serve", "-listen", ":443,:8443", "-public", "/tmp/ech-public.json"],
                           copies=[(self.ech_fixture, "/ech-fixture")], entrypoint="/ech-fixture")
        def ready():
            self.require_running(backend)
            return '"status":"ready"' in self.docker("logs", backend).stdout.replace(" ", "")
        self.wait("ECH fixture ready", ready)
        public = Path(self.tls_dir.name) / "ech-public.json"
        self.docker("cp", backend + ":/tmp/ech-public.json", str(public))
        network = self.inspect(backend)["NetworkSettings"]["Networks"][self.network]
        addresses = [("ipv4", network["IPAddress"])]
        if self.ipv6:
            addresses.append(("ipv6", str(ipaddress.ip_address(network["GlobalIPv6Address"]))))
        directories = []
        for family, ip in addresses:
            for port in (443, 8443):
                phase = f"ech-{family}-{port}"
                name = self.run_id + "-" + phase
                address = f"[{ip}]:{port}" if family == "ipv6" else f"{ip}:{port}"
                self.client_owners[name] = self.namespace_owner
                self.run_container(name, "--network", "container:" + self.namespace_owner,
                                   command=["probe", "-address", address, "-public", "/ech-public.json"],
                                   copies=[(self.ech_fixture, "/ech-fixture"), (public, "/ech-public.json")],
                                   entrypoint="/ech-fixture")
                report = self.collect_client(phase, name)
                assert all(check["status"] == "passed" for check in report["checks"]), "real ECH fixture check failed"
                time.sleep(1)
                directory = self.snapshot(phase)
                self.verify_connection_paths(report["connections"], self.events(directory), phase + ".metadata_paths")
                directories.append(directory)
        self.add("real_ech_encrypted_session", "passed", {
            "fixture_binary_sha256": hashlib.sha256(self.ech_fixture.read_bytes()).hexdigest(),
            "fixture_source_sha256": hashlib.sha256((HERE / "ech_fixture.go").read_bytes()).hexdigest(),
            "families": [family for family, _ in addresses], "ports": [443, 8443],
            "monitor_hostname_observation": "unknown"})
        return directories

    def collector_failure(self):
        before = self.gateway_status()
        pid = int(before["collector_pid"])
        self.docker("exec", self.gateway, "python3", "-c",
                    "import os,signal,sys;os.kill(int(sys.argv[1]),signal.SIGSTOP)", str(pid))
        report = self.client("collector-stopped")
        assert all(check["status"] == "passed" for check in report["checks"]), "traffic failed during collector stop"
        self.wait("stopped collector replaced", lambda: self.gateway_status().get("collector_pid") not in (None, pid)
                  and self.gateway_status().get("collector_healthy"), seconds=25)
        after = self.gateway_status()
        assert after["event_loss_known"] and "observation_gap" in after["degraded_components"]
        assert after["counts"]["collector_restarts"] > before["counts"]["collector_restarts"]
        assert after["sing_box_pid"] == before["sing_box_pid"], "observer failure restarted healthy relay"
        report = self.client("collector-recovered")
        assert all(check["status"] == "passed" for check in report["checks"]), "traffic failed after collector recovery"
        time.sleep(1)
        directory = self.snapshot("collector-recovered")
        rows = self.events(directory)
        assert any(row.get("event") == "observation_gap" and row.get("reason") == "collector_restarted"
                   for row in rows), "collector restart observation gap marker missing"
        details = self.assert_phase_path("collector-recovered", "proxy", rows)
        self.add("stopped_collector_recovered_without_blocking", "passed", {
            "old_pid": pid, "new_pid": after["collector_pid"], "observation_gap_visible": True,
            "relay_unchanged": True, **details})
        return directory

    def expired_flow_events(self):
        connections = [c for report in self.clients if report["phase"] == "baseline"
                       for c in report["connections"] if c["protocol"] == "udp" and c["destination_port"] == 123]
        assert len(connections) == (2 if self.ipv6 else 1)
        # Expiration notifications omit the timeout field on this kernel.
        # Deleting a still-live tuple produces a different format and is not a
        # substitute. Change only each known synthetic flow's timeout, then
        # reuse the tuple so the kernel observes its expiry deterministically.
        for connection in connections:
            self.docker("exec", self.gateway, "conntrack", "-U", "-p", "udp", "-f", connection["family"],
                        "--orig-dst", connection["destination_ip"], "--sport", connection["source_port"],
                        "--dport", "123", "--timeout", "1")
        script = '''import json,socket,sys,time
connections=json.loads(sys.argv[1])
time.sleep(2)
checks=[]
for c in connections:
 family=socket.AF_INET6 if c['family']=='ipv6' else socket.AF_INET
 with socket.socket(family,socket.SOCK_DGRAM) as sock:
  sock.settimeout(4)
  sock.bind(('::' if family==socket.AF_INET6 else '0.0.0.0',c['source_port']))
  sock.connect((c['destination_ip'],c['destination_port']))
  sock.send(b'awoki-expired-flow-fixture')
  assert sock.recv(128)==b'awoki-expired-flow-fixture'
 checks.append({'name':c['family']+'.expired_tuple_reuse','status':'passed'})
print(json.dumps({'phase':'flow-expiry','checks':checks,'connections':connections}))
'''
        name = self.run_id + "-flow-expiry"
        self.client_owners[name] = self.namespace_owner
        self.run_container(name, "--network", "container:" + self.namespace_owner,
                           command=["-c", script, json.dumps(connections)])
        self.collect_client("flow-expiry", name)
        time.sleep(1)
        directory = self.snapshot("flow-expiry")
        rows = self.events(directory)
        for connection in connections:
            ended = [row for row in rows if row.get("event") == "flow_end" and row.get("transport") == "udp"
                     and row.get("destination_ip") == connection["destination_ip"]
                     and row.get("source_port") == connection["source_port"] and row.get("destination_port") == 123]
            assert ended, "expired UDP end missing: " + connection["family"]
            assert all(row["path"] == "direct" for row in ended)
            if self.accounting_configured:
                assert any(row.get("original_bytes", 0) > 0 and row.get("reply_bytes", 0) > 0 for row in ended)
        self.add("expired_udp_flow_end_observed", "passed", {"families": [c["family"] for c in connections],
                 "exact_synthetic_tuples_only": True, "timeout_seconds": 1})
        return directory

    def snapshot(self, stage):
        directory = self.output / (stage + "-logs")
        directory.mkdir()
        self.docker("cp", self.gateway + ":/var/log/awoki-network-monitor/.", str(directory))
        logs = self.docker("logs", self.gateway)
        (self.output / (stage + "-gateway-stdout.log")).write_text(logs.stdout)
        (self.output / (stage + "-gateway-stderr.log")).write_text(logs.stderr)
        status = self.gateway_status()
        (self.output / (stage + "-status.json")).write_text(json.dumps(status, indent=2, sort_keys=True) + "\n")
        return directory

    def events(self, directory):
        rows = []
        for path in sorted(directory.glob("activity.jsonl*")):
            for line in path.read_text().splitlines():
                if line.strip():
                    value = json.loads(line)
                    assert isinstance(value, dict)
                    rows.append(value)
        return rows

    def verify_metadata_family(self, directory, destination, family):
        events = self.events(directory)
        assert events, "no JSONL events"
        flows = [e for e in events if e.get("destination_ip") == destination]
        assert flows, "no fixture destination flow events"
        observed = {int(e.get("destination_port") or 0) for e in flows}
        assert {22, 53, 80, 123, 443, 5432, 6379, 8080, 8099, 8443, 9000, 9001, 65535} <= observed, sorted(observed)
        for row in flows:
            for key in ("timestamp", "event", "workload", "transport", "source_ip", "source_port",
                        "destination_ip", "destination_port", "path", "observation", "hostname_source", "family"):
                assert key in row, ("missing_field", key)
            assert row["workload"] == "native-synthetic-test"
            assert row["family"] == family
            assert row.get("counts_scope") == "network_leg"
        proxied = [e for e in flows if e.get("path") == "proxy"]
        direct = [e for e in flows if e.get("path") == "direct"]
        assert proxied and direct, "both proxy and direct observations are required"
        assert {80, 443} <= {e.get("destination_port") for e in proxied}
        assert {8080, 9000, 9001, 53, 8099} <= {e.get("destination_port") for e in direct}
        assert all(e.get("path") == "direct" for e in flows
                   if e.get("transport") != "tcp" or e.get("destination_port") not in {80, 443})
        udp443 = [e for e in flows if e.get("destination_port") == 443 and e.get("transport") == "udp"]
        assert udp443 and all(e.get("path") == "direct" for e in udp443), "UDP443 must stay direct"
        def positive_bytes(value, parent=""):
            if isinstance(value, dict):
                return any(positive_bytes(v, k) for k, v in value.items())
            return "byte" in parent.lower() and isinstance(value, (int, float)) and value > 0
        has_bytes = any(positive_bytes(row) for row in flows)
        if self.accounting_configured:
            assert has_bytes, "kernel accounting was enabled but no positive byte counters were observed"
        self.add(family + ".kernel_byte_counters", "passed" if has_bytes else "skipped", {
            "positive_counters_observed": has_bytes,
            "reason": "observed native kernel counters" if has_bytes else "kernel accounting unavailable; byte counts remain unknown"})
        self.add(family + ".event_metadata", "passed", {"flow_events": len(flows),
                 "observed_ports": sorted(observed), "proxied_events": len(proxied), "direct_events": len(direct),
                 "counts_scope": sorted({str(e.get("counts_scope")) for e in flows})})
        connections = [c for p in self.clients if p["phase"] == "baseline" for c in p["connections"]
                       if c["destination_ip"] == destination and
                       c["test"] in {"raw_tcp80_unknown", "tls443_no_sni_unknown", "controlled_refusal_unknown"}]
        matched = []
        for connection in connections:
            rows = [e for e in flows if int(e.get("source_port") or 0) == connection["source_port"]
                    and int(e.get("destination_port") or 0) == connection["destination_port"]]
            assert rows, "unknown-host test flow missing: " + connection["test"]
            assert all(e.get("hostname") is None and e.get("hostname_source") == "unknown" for e in rows)
            matched.append(connection["test"])
        assert len(matched) == 3, matched
        self.add(family + ".unknown_hostname_is_not_invented", "passed", {"matched_cases": matched})
        connections = [c for p in self.clients if p["phase"] == "baseline" for c in p["connections"]
                       if c["destination_ip"] == destination]
        self.verify_connection_paths(connections, events, family + ".all_port_paths_observed")

    def verify_connection_paths(self, connections, events, name):
        matched = []
        for connection in connections:
            expected = "proxy" if connection["protocol"] == "tcp" and connection["destination_port"] in {80, 443} else "direct"
            rows = [row for row in events if row.get("destination_ip") == connection["destination_ip"]
                    and row.get("destination_port") == connection["destination_port"]
                    and row.get("source_port") == connection["source_port"]
                    and row.get("transport") == connection["protocol"] and row.get("family") == connection["family"]]
            assert rows and any(row.get("path") == expected for row in rows), \
                f"missing {expected} event: {connection}"
            assert all(row.get("hostname") is None and row.get("process") is None for row in rows)
            matched.append({"test": connection["test"], "family": connection["family"],
                            "transport": connection["protocol"], "port": connection["destination_port"], "path": expected})
        assert matched, "no test connections recorded"
        self.add(name, "passed", {"matched_connections": len(matched), "cases": matched})

    def verify_metadata(self, directory):
        self.verify_metadata_family(directory, self.backend_ip, "ipv4")
        if self.backend_ipv6:
            self.verify_metadata_family(directory, self.backend_ipv6, "ipv6")

    def assert_phase_path(self, phase, expected_path, events):
        connections = [c for report in self.clients if report["phase"] == phase
                       for c in report["connections"] if c["destination_port"] in {80, 443} and c["protocol"] == "tcp"]
        assert len(connections) == (4 if self.backend_ipv6 else 2), connections
        for connection in connections:
            rows = [event for event in events if
                    event.get("source_port") == connection["source_port"] and
                    event.get("destination_port") == connection["destination_port"] and
                    event.get("destination_ip") == connection["destination_ip"] and
                    event.get("family") == connection["family"]]
            assert any(row.get("path") == expected_path for row in rows), \
                f"{phase}: missing {expected_path} for {connection['family']} port {connection['destination_port']}"
        return {"matched_connections": len(connections),
                "families": sorted({connection["family"] for connection in connections})}

    def privacy(self, directories):
        inspected = []
        for directory in directories:
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                content = path.read_bytes()
                assert CANARY.encode() not in content, "synthetic credential canary leaked: " + path.name
                assert b"api_key=" not in content and b"session=" not in content, "request content logged: " + path.name
                assert b"inner.ech.fixture.test" not in content and b"outer.ech.fixture.test" not in content, "TLS name logged: " + path.name
                assert b"awoki-ech-encrypted-body" not in content, "encrypted fixture body logged: " + path.name
                inspected.append(str(path.relative_to(self.output)))
        for path in self.output.glob("*-gateway-*.log"):
            assert CANARY.encode() not in path.read_bytes(), "canary leaked into container output"
            inspected.append(path.name)
        return {"files_checked": inspected, "header_query_cookie_canary_absent": True}

    def relay_failure(self, hung=False):
        status = self.gateway_status()
        pid = int(status["sing_box_pid"])
        if not hung:
            streaming_client = self.start_client("existing-stream")
            self.wait("existing stream ready", lambda: "existing-stream-ready" in
                      self.docker("logs", streaming_client).stderr)
        failure_signal = "SIGSTOP" if hung else "SIGKILL"
        expected_reasons = {"relay_forward_probe_failed"} if hung else {"relay_exited", "relay_forward_probe_failed"}
        fallback_phase = "hung-fallback" if hung else "fallback"
        recovered_phase = "hung-recovered" if hung else "recovered"
        self.docker("exec", self.gateway, "python3", "-c",
                    "import os,signal,sys;os.kill(int(sys.argv[1]),getattr(signal,sys.argv[2]))", str(pid), failure_signal)
        self.wait("relay exit observed", lambda: not self.gateway_status().get("sing_box_pid"), seconds=8)
        self.add(fallback_phase + ".relay_forced_failure", "passed", {"target_pid": pid, "signal": failure_signal})
        if not hung:
            self.collect_client("existing-stream", streaming_client)
        self.client(fallback_phase)
        time.sleep(1)
        directory = self.snapshot(fallback_phase)
        events = self.events(directory)
        assert any(e.get("path") == "fallback_direct" and e.get("reason") in expected_reasons for e in events), \
            "missing relay failure transition"
        fallback_evidence = self.assert_phase_path(fallback_phase, "fallback_direct", events)
        self.add(fallback_phase + ".fallback_is_observable", "passed", {"new_connections": True,
                 **fallback_evidence,
                 "scope": "New connections only; open stream replay is not claimed"})
        self.wait("relay recovery", lambda: int(self.gateway_status().get("sing_box_pid") or 0) > 0, seconds=30)
        self.client(recovered_phase)
        time.sleep(1)
        recovered = self.snapshot(recovered_phase)
        rows = self.events(recovered)
        recovery_evidence = self.assert_phase_path(recovered_phase, "proxy", rows)
        self.add(recovered_phase + ".relay_recovered_proxy_path", "passed",
                 {**self.gateway_status(), **recovery_evidence})
        return [directory, recovered]

    def gateway_death(self):
        # The capability-free namespace owner keeps Docker's endpoints alive.
        # SIGKILL removes the monitor/relay without running any rule cleanup.
        client = self.start_client("gateway-death", start_delay=5)
        self.wait("surviving workload ready", lambda: "delayed-client-ready" in self.docker("logs", client).stderr)
        killed_at = time.monotonic()
        self.docker("kill", "--signal", "KILL", self.gateway)
        assert not self.inspect(self.gateway)["State"]["Running"]
        self.require_running(self.namespace_owner)
        report = self.collect_client("gateway-death", client)
        assert all(c["status"] == "passed" for c in report["checks"]), "new requests failed after whole gateway death"
        self.add("kernel_lease_after_whole_gateway_sigkill", "passed", {
            "signal": "SIGKILL", "client_started_before_gateway_death": True,
            "namespace_owner_survived": True,
            "probe_start_delay_seconds": 5, "elapsed_seconds": round(time.monotonic() - killed_at, 3),
            "families": ["ipv4", "ipv6"] if self.backend_ipv6 else ["ipv4"],
            "scope": "Existing namespace/new HTTP, TLS, direct TCP/UDP; dead observer cannot log new events"})

    def degraded_start(self):
        gateway = self.run_id + "-degraded-gateway"
        namespace_owner = self.run_id + "-degraded-netns"
        self.run_namespace_owner(namespace_owner)
        self.run_container(gateway, "--network", "container:" + namespace_owner,
                           "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "KILL",
                           "--env", "AWOKI_NETMON_WORKLOAD=native-synthetic-degraded",
                           "--env", f"AWOKI_NETMON_LOG_MAX_BYTES={LOG_LIMIT}",
                           "--env", f"AWOKI_NETMON_LOG_BACKUPS={LOG_BACKUPS}",
                           command=["/opt/awoki-netmon/gateway.py", "run"], gateway=True)
        self.wait("explicitly degraded gateway health", lambda: self.gateway_healthy(gateway))
        status = self.gateway_status(gateway)
        assert status.get("mode") == "degraded_direct" and not status.get("proxy_active"), status
        assert status.get("degraded_components"), "degradation must be explicit"
        self.add("startup_without_network_capabilities_is_explicit", "passed", status)
        report = self.client("degraded", gateway=namespace_owner)
        assert all(c["status"] == "passed" for c in report["checks"]), "degraded startup blocked new traffic"
        self.container_diagnostics(gateway, "degraded")
        self.docker("stop", "--time", "3", gateway)
        self.docker("stop", "--time", "3", namespace_owner)
        self.add("degraded_start_preserves_new_connections", "passed", {
            "absent_capabilities": ["NET_ADMIN", "NET_RAW"],
            "families": ["ipv4", "ipv6"] if self.backend_ipv6 else ["ipv4"],
            "scope": "HTTP/TLS/TCP/UDP succeed with explicit degraded status; unavailable collector events are not claimed"})

    def bounded_logs(self):
        self.client("logstress")
        time.sleep(2)
        directory = self.snapshot("bounded")
        details = {}
        for base in ("activity.jsonl", "activity.log"):
            files = list(directory.glob(base + "*"))
            assert files, "missing " + base
            assert len(files) <= LOG_BACKUPS + 1, [p.name for p in files]
            assert any(p.name != base for p in files), "rotation was not exercised: " + base
            sizes = {p.name: p.stat().st_size for p in files}
            assert all(size <= LOG_LIMIT for size in sizes.values()), sizes
            details[base] = sizes
        self.events(directory)  # Every retained JSONL record must remain parseable.
        self.add("bounded_logs_and_rotation", "passed", {"max_bytes": LOG_LIMIT,
                 "backups": LOG_BACKUPS, "retained_files": details})
        return directory

    def cleanup(self):
        failures = []
        for name in reversed(self.containers):
            probe = self.docker("container", "inspect", name, check=False)
            if probe.returncode:
                message = probe.stderr.lower()
                if not (name.lower() in message and
                        ("no such container" in message or "no such object" in message)):
                    failures.append("container cleanup unconfirmed: " + name + ": " + probe.stderr[-500:])
                continue
            item = json.loads(probe.stdout)[0]
            if (item.get("Config", {}).get("Labels") or {}).get(LABEL) != self.run_id:
                failures.append("refused unowned container: " + name)
                continue
            result = self.docker("rm", "--force", name, check=False)
            if result.returncode:
                failures.append("container cleanup failed: " + name + ": " + result.stderr[-500:])
        if self.network_created:
            probe = self.docker("network", "inspect", self.network, check=False)
            if probe.returncode:
                message = probe.stderr.lower()
                if not (self.network.lower() in message and
                        ("no such network" in message or ("network" in message and "not found" in message))):
                    failures.append("network cleanup unconfirmed: " + self.network + ": " + probe.stderr[-500:])
            else:
                item = json.loads(probe.stdout)[0]
                if (item.get("Labels") or {}).get(LABEL) != self.run_id:
                    failures.append("refused unowned network: " + self.network)
                else:
                    result = self.docker("network", "rm", self.network, check=False)
                    if result.returncode:
                        failures.append("network cleanup failed: " + result.stderr[-500:])
        self.tls_dir.cleanup()
        self.add("owned_resource_cleanup", "failed" if failures else "passed", {"errors": failures})

    def execute(self):
        directories = []
        try:
            self.setup()
            directories.append(self.health_listener())
            self.check("health_server_resource_bounds", self.health_server)
            self.client("baseline")
            time.sleep(3)
            baseline = self.snapshot("baseline")
            directories.append(baseline)
            self.check("baseline_event_contract", lambda: self.verify_metadata(baseline))
            for name, operation in (("expired_flow_suite", self.expired_flow_events),
                                    ("loopback_suite", self.loopback),
                                    ("encrypted_ech_suite", self.encrypted_ech),
                                    ("collector_failure_suite", self.collector_failure)):
                try:
                    result = operation()
                    directories.extend(result if isinstance(result, list) else [result])
                except Exception as exc:
                    self.add(name, "failed", error=f"{type(exc).__name__}: {exc}")
            try:
                directories.extend(self.relay_failure())
            except Exception as exc:
                self.add("relay_failure_and_recovery", "failed", error=str(exc))
            try:
                directories.extend(self.relay_failure(hung=True))
            except Exception as exc:
                self.add("hung_relay_failure_and_recovery", "failed", error=str(exc))
            try:
                directories.append(self.bounded_logs())
            except Exception as exc:
                self.add("bounded_logs_and_rotation", "failed", error=str(exc))
            self.check("no_sensitive_request_data_in_monitor_logs", lambda: self.privacy(directories))
            status = self.gateway_status()
            self.check("synthetic_events_have_no_parse_loss", lambda: self.require_no_parse_loss(status))
            self.check("degraded_start_without_network_capabilities", self.degraded_start)
            self.check("whole_gateway_death", self.gateway_death)
            if not self.ipv6:
                self.add("ipv6", "skipped", {"reason": "IPv4-only invocation; use --ipv6 for the isolated dualstack suite"})
        except BaseException as exc:
            self.add("suite_execution", "failed", error=f"{type(exc).__name__}: {exc}")
            try:
                if self.gateway in self.containers:
                    self.snapshot("failure")
            except Exception:
                pass
        finally:
            if any(check["status"] == "failed" for check in self.checks):
                captured = []
                for name in dict.fromkeys(self.containers):
                    try:
                        captured.append(self.container_diagnostics(name))
                    except Exception as exc:
                        captured.append({"name": name, "diagnostic_error": str(exc)})
                (self.output / "failure-container-index.json").write_text(
                    json.dumps(captured, indent=2, sort_keys=True) + "\n")
            try:
                self.cleanup()
            except Exception as exc:
                self.add("owned_resource_cleanup", "failed", error=str(exc))
            counts = {state: sum(c["status"] == state for c in self.checks) for state in ("passed", "failed", "skipped")}
            report = {"schema_version": 1, "run_id": self.run_id, "image": self.image,
                      "started_at": self.started, "finished_at": datetime.now(timezone.utc).isoformat(),
                      "status": "failed" if counts["failed"] else "passed_with_explicit_skips" if counts["skipped"] else "passed",
                      "counts": counts, "checks": self.checks,
                      "safety_scope": {"synthetic_only": True, "internal_docker_network": True,
                                       "public_endpoints": [], "real_credentials": False,
                                       "image_pull_or_build": False},
                      "families_requested": ["ipv4", "ipv6"] if self.ipv6 else ["ipv4"],
                      "limitations": ["Only the observed native Linux/Docker run is evidence.",
                                      "Forced relay failure validates new connections; existing streams may drop."] +
                                     ([] if self.ech_fixture else ["No actual ECH encrypted session was exercised."]) +
                                     ([] if self.ipv6 else ["IPv6 traffic was not exercised."])}
            (self.output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps({"report": str(self.output / "report.json"), "status": report["status"], "counts": counts}), flush=True)
        return 1 if counts["failed"] else 0

    @staticmethod
    def require_no_parse_loss(status):
        counts = status["counts"]
        assert counts["unparsed_lines"] == 0 and counts["oversize_lines"] == 0, counts
        return {"unparsed_lines": counts["unparsed_lines"], "oversize_lines": counts["oversize_lines"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="awoki-network-monitor:local")
    parser.add_argument("--ipv6", action="store_true", help="Require dualstack protocol, metadata, and failure tests")
    parser.add_argument("--ech-fixture", type=Path, help="Optional compiled ech_fixture.go binary for this Docker platform")
    parser.add_argument("--output-dir", type=Path,
                        help="New directory for exact reports/logs (must not already exist)")
    args = parser.parse_args()
    if not shutil.which("docker") or not shutil.which("openssl"):
        parser.error("docker and openssl must be installed; no dependency downloads are performed")
    output = args.output_dir or Path(tempfile.gettempdir()) / ("awoki-netmon-report-" + uuid.uuid4().hex[:12])
    driver = Driver(args.image, output, ipv6=args.ipv6, ech_fixture=args.ech_fixture)
    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    return driver.execute()


if __name__ == "__main__":
    raise SystemExit(main())
