"""Real Qdrant and MCP checks in disposable, internal-only Compose projects.

No checkout .env, live volumes, provider credentials or public endpoints are used.
Images must already exist locally. The standalone test runs the real MCP launcher.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
LABEL = "xyz.awoki.network-monitor-services-test"


class Rpc:
    def __init__(self, command, env, cwd, log):
        self.messages = queue.Queue()
        self.log = log.open("w")
        self.process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True, bufsize=1)
        self.sequence = 0
        self.invalid = []
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            while True:
                line = self.process.stdout.readline(2 * 1024 * 1024)
                if not line:
                    self.messages.put(RuntimeError("MCP stdout closed"))
                    return
                try:
                    value = json.loads(line)
                    assert value.get("jsonrpc") == "2.0"
                    self.messages.put(value)
                except (ValueError, AttributeError, AssertionError):
                    self.invalid.append("non_protocol_stdout")
                    self.messages.put(RuntimeError("non-protocol MCP stdout"))
                    return
        except OSError as exc:
            self.messages.put(exc)

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None, timeout=45):
        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}})
        end = time.monotonic() + timeout
        while True:
            message = self.messages.get(timeout=max(0.01, end - time.monotonic()))
            if isinstance(message, Exception):
                raise message
            if message.get("id") == self.sequence:
                assert "error" not in message, str(message.get("error"))
                return message["result"]
            assert "id" not in message, "unexpected response correlation"
            assert time.monotonic() < end, "MCP response deadline"

    def initialize(self):
        result = self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "awoki-network-fixture", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = self.request("tools/list")["tools"]
        names = {tool["name"] for tool in tools}
        assert {"harness_status", "project_create", "project_capture", "retrieval_probe"} <= names
        self.call("harness_status")
        return {"protocol": result["protocolVersion"], "tools": len(tools), "stdout_protocol_only": True}

    def call(self, name, arguments=None):
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        assert not result.get("isError"), str(result)[:1000]
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.reader.join(timeout=1)
        self.process.stdout.close()
        self.log.close()


class Services:
    def __init__(self, args):
        self.args = args
        self.output = args.output_dir.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.temporary = tempfile.TemporaryDirectory(prefix="awoki-services-fixture-")
        self.root = Path(self.temporary.name)
        self.project = "awoki-services-" + uuid.uuid4().hex[:12]
        self.runtime = args.runtime
        self.service = "awoki-mcp" if self.runtime == "mcp" else "awoki-opencode-ssh"
        self.file = "docker-compose.yml" if self.runtime == "mcp" else "docker-compose.opencode.yml"
        self.checks = []
        self.sessions = []
        self.observed_connections = []
        self.env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_CONFIG_HOME"}}
        self.env.update(AWOKI_ROOT=str(self.root), AWOKI_COMPOSE_PROJECT_NAME=self.project,
                        AWOKI_QDRANT_HOST_URL="http://127.0.0.1:1", AWOKI_QDRANT_WAIT_SECONDS="12")

    def run(self, command, timeout=90, check=True):
        result = subprocess.run(list(map(str, command)), cwd=self.root, env=self.env, text=True,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f"{Path(command[0]).name} failed ({result.returncode}): {result.stderr[-2500:]}")
        return result

    def docker(self, *args, **kwargs):
        return self.run(["docker", *args], **kwargs)

    def compose(self, *args, **kwargs):
        return self.run([self.root / ".harness/bin/awoki-compose", "-f", self.root / self.file, *args], **kwargs)

    def record(self, name, **details):
        row = {"name": name, "status": "passed", "details": details}
        self.checks.append(row)
        print(json.dumps(row), flush=True)

    def inspect(self, identity):
        item = json.loads(self.docker("inspect", identity).stdout)[0]
        assert item["Config"]["Labels"].get(LABEL) == self.project
        return item

    def service_id(self, service):
        found = self.compose("ps", "-a", "-q", service).stdout.split()
        assert len(found) == 1, (service, len(found))
        return self.inspect(found[0])["Id"]

    def setup(self):
        for image in (self.args.image, self.args.monitor_image, self.args.qdrant_image,
                      "awoki-opencode-ssh:latest"):
            self.docker("image", "inspect", image)
        # Copy only repository-controlled host launch code, never runtime state.
        for name in ("awoki-compose", "awoki-network-monitor", "mcp-docker", "wait-qdrant", "awoki-backup"):
            target = self.root / ".harness/bin" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / ".harness/bin" / name, target)
        for name in ("backup.py", "check_network_monitor_compose.py"):
            source = ROOT / ".harness" / name
            if source.exists():
                shutil.copy2(source, self.root / ".harness" / name)
        for name in ("docker-compose.netmon.yml", "docker-compose.opencode.netmon.yml"):
            text = (ROOT / name).read_text().replace("image: awoki-network-monitor:local",
                                                   "image: " + self.args.monitor_image)
            (self.root / name).write_text(text)
        (self.root / ".network-monitor").mkdir()
        (self.root / ".network-monitor/mode").write_text("monitor\n")
        labels = {LABEL: self.project}
        clean = ["/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp",
                 "AWOKI_ROOT=/testsrc", "HARNESS_ROOT=/testsrc", "AWOKI_MODE=docker",
                 "AWOKI_GLOBAL_ROOT=/tmp/awoki-fixture-global", "AWOKI_QDRANT_URL=http://qdrant:6333",
                 "QDRANT_URL=http://qdrant:6333", "AWOKI_EMBEDDING_PROVIDER=hash",
                 "AWOKI_ALLOW_HASH_EMBEDDINGS=1", "AWOKI_VECTOR_SIZE=64", "AWOKI_RERANK_ENABLED=0"]
        app = {"image": self.args.image, "pull_policy": "never", "labels": labels,
               "working_dir": "/testsrc", "stdin_open": True, "tty": False,
               "entrypoint": clean, "command": ["python3", ".harness/server.py"],
               "networks": ["awoki-data", "awoki-egress"], "mem_limit": "1g", "pids_limit": 128,
               "security_opt": ["no-new-privileges:true"], "depends_on": {"qdrant": {"condition": "service_started"}}}
        qdrant = {"image": self.args.qdrant_image, "pull_policy": "never", "labels": labels,
                  "environment": {"QDRANT__TELEMETRY_DISABLED": "true"},
                  "networks": ["awoki-data"], "volumes": ["qdrant_fixture_data:/qdrant/storage"],
                  "mem_limit": "512m", "pids_limit": 128}
        existing = self.docker("network", "ls", "-q").stdout.split()
        occupied = []
        if existing:
            for network in json.loads(self.docker("network", "inspect", *existing).stdout):
                occupied.extend(ipaddress.ip_network(item["Subnet"]) for item in (network.get("IPAM", {}).get("Config") or []) if item.get("Subnet"))
        start = int(self.project[-2:], 16)
        subnet = None
        for offset in range(256):
            candidate = ipaddress.ip_network(f"10.254.{(start + offset) % 256}.0/24")
            if not any(candidate.overlaps(other) for other in occupied if other.version == 4):
                subnet = str(candidate)
                break
        assert subnet is not None, "no unused fixture subnet"
        common = {"name": self.project,
                  "networks": {n: {"internal": True, "labels": labels} for n in ("awoki-data", "awoki-egress")},
                  "volumes": {n: {"labels": labels} for n in ("qdrant_fixture_data", "awoki_network_monitor_logs")}}
        common["networks"]["awoki-data"]["ipam"] = {"config": [{"subnet": subnet}]}
        monitor = {"image": self.args.monitor_image, "labels": labels, "pull_policy": "never",
                   "mem_limit": "512m", "pids_limit": 128}
        keeper = {"image": self.args.monitor_image, "labels": labels, "pull_policy": "never",
                  "mem_limit": "64m", "pids_limit": 16}
        for variant, filename in (("awoki-mcp", "docker-compose.yml"),
                                  ("awoki-opencode-ssh", "docker-compose.opencode.yml")):
            value = dict(app)
            if variant == "awoki-opencode-ssh":
                value.update(image="awoki-opencode-ssh:latest", working_dir="/tmp",
                             command=["python3", "-c", "import time; time.sleep(3600)"])
            model = dict(common, services={"qdrant": qdrant, "awoki-netmon": monitor,
                         "awoki-netns": keeper, variant: value})
            (self.root / filename).write_text(json.dumps(model))
        if self.runtime == "opencode":
            # Temporary ports only; no fixture uses a public interface.
            import socket
            sockets = [socket.socket() for _ in range(3)]
            try:
                for sock in sockets:
                    sock.bind(("127.0.0.1", 0))
                self.env.update(zip(("AWOKI_OPENCODE_SSH_PORT", "AWOKI_OPENCODE_WEB_PORT", "AWOKI_LAVISH_PORT"),
                                    (str(sock.getsockname()[1]) for sock in sockets)))
            finally:
                for sock in sockets:
                    sock.close()

    def session(self, name):
        rpc = Rpc([str(self.root / ".harness/bin/mcp-docker")], self.env, self.root,
                  self.output / (name + "-stderr.log"))
        self.sessions.append(rpc)
        details = rpc.initialize()
        self.record(name, **details)
        return rpc

    def app_id(self):
        if self.runtime == "opencode":
            return self.service_id(self.service)
        ids = self.docker("ps", "-q", "--filter", "label=" + LABEL + "=" + self.project,
                          "--filter", "label=com.docker.compose.service=awoki-mcp").stdout.split()
        assert len(ids) == len(self.sessions), (len(ids), len(self.sessions))
        return self.inspect(ids[0])["Id"]

    def copy_probes(self, app):
        for name in ("qdrant_probes.py", "mcp_probes.py", "opencode_mcp_probe.py"):
            self.docker("cp", str(HERE / name), app + ":/tmp/" + name)

    def probe(self, app, name, script, *arguments, user=None):
        command = ["exec"] + (["--user", user] if user else []) + [app, "/usr/bin/env", "-i",
                   "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "python3", "/tmp/" + script, *arguments]
        result = self.docker(*command, check=False, timeout=150)
        (self.output / (name + ".json")).write_text(result.stdout)
        (self.output / (name + ".stderr.log")).write_text(result.stderr)
        report = json.loads(result.stdout)
        assert report.get("checks"), "probe returned no checks"
        for check in report["checks"]:
            row = dict(check, name=name + "." + check["name"])
            self.checks.append(row)
            print(json.dumps(row), flush=True)
        assert result.returncode == 0 and all(c["status"] == "passed" for c in report["checks"]), name + " failed"
        self.observed_connections.extend(report.get("connections", []))
        return report

    def qdrant(self, app, name, phase="exercise"):
        return self.probe(app, name, "qdrant_probes.py", "--host", "qdrant", "--prefix", "nm_" + self.project[-12:], "--phase", phase)

    def ready(self):
        env = dict(self.env, AWOKI_QDRANT_WAIT_COMPOSE_FILE=str(self.root / self.file),
                   AWOKI_QDRANT_WAIT_SERVICE=self.service)
        result = subprocess.run([self.root / ".harness/bin/wait-qdrant"], env=env, cwd=self.root,
                                text=True, capture_output=True, timeout=35)
        assert result.returncode == 0, result.stderr[-2500:]
        assert not result.stdout.strip(), "readiness polluted stdout"

    def topology(self, app):
        owner, monitor, database = (self.service_id(n) for n in ("awoki-netns", "awoki-netmon", "qdrant"))
        assert self.inspect(app)["HostConfig"]["NetworkMode"] == "container:" + owner
        assert self.inspect(monitor)["HostConfig"]["NetworkMode"] == "container:" + owner
        db = self.inspect(database)
        assert not db["HostConfig"].get("PortBindings"), "test database must have no host port"
        assert len(db["NetworkSettings"]["Networks"]) == 1
        for network in self.inspect(owner)["NetworkSettings"]["Networks"]:
            value = json.loads(self.docker("network", "inspect", network).stdout)[0]
            assert value["Internal"] and value["Labels"][LABEL] == self.project
        self.record("real_qdrant_internal_only", qdrant_image=db["Config"]["Image"], host_ports=[],
                    host_readiness_url_deliberately_unusable=True, shared_namespace=True)

    def database_restart(self, app):
        self.qdrant(app, "seed", "seed")
        database = self.service_id("qdrant")
        self.docker("stop", database)
        self.probe(app, "mcp_database_down", "mcp_probes.py", "--source-root", "/testsrc",
                   "--qdrant-url", "http://qdrant:6333", "--expect-qdrant", "unavailable")
        for rpc in self.sessions:
            rpc.call("harness_status")
        self.docker("start", database)
        self.ready()
        self.qdrant(app, "after_database_restart", "verify")
        self.record("database_restart_preserved_data_and_mcp")

    def database_new_address(self, app):
        database = self.service_id("qdrant")
        network, attachment = next(iter(self.inspect(database)["NetworkSettings"]["Networks"].items()))
        old_ip = attachment["IPAddress"]
        self.compose("stop", "qdrant")
        self.compose("rm", "-f", "qdrant")
        holder = self.project + "-old-ip"
        self.docker("run", "-d", "--pull=never", "--name", holder, "--label", LABEL + "=" + self.project,
                    "--network", network, "--ip", old_ip, "--cap-drop", "ALL", "--memory", "64m",
                    "--pids-limit", "16", self.args.monitor_image, "python3", "-c", "import time; time.sleep(3600)")
        self.compose("up", "-d", "--no-build", "--pull", "never", "qdrant")
        self.ready()
        new_ip = self.inspect(self.service_id("qdrant"))["NetworkSettings"]["Networks"][network]["IPAddress"]
        assert old_ip != new_ip
        self.qdrant(app, "after_dns_address_change", "verify")
        for rpc in self.sessions:
            result = rpc.call("retrieval_probe", {"probe_embedding": False, "probe_qdrant": True, "probe_reranker": False})
            assert result["qdrant"]["available"] is True, "existing MCP session did not recover Qdrant DNS"
        self.record("database_recreation_dns_and_volume", old_ip=old_ip, new_ip=new_ip)

    def observer_integrity(self, stage):
        monitor = self.service_id("awoki-netmon")
        result = json.loads(self.docker("exec", monitor, "python3", "/opt/awoki-netmon/gateway.py", "status").stdout)
        assert result["ready"] and result["proxy_active"] and result["collector_healthy"], "observer unexpectedly degraded"
        counts = result["counts"]
        for key in ("unparsed_lines", "oversize_lines", "conntrack_enobufs", "collector_reader_failures", "records_not_persisted", "ignored_control_events"):
            assert counts[key] == 0, (stage, key, counts[key])
        self.record("observer_integrity_" + stage, counts=counts)

    def monitor_outage(self, app):
        monitor = self.service_id("awoki-netmon")
        self.observer_integrity("before_outage")
        self.docker("stop", monitor)
        before = len(self.observed_connections)
        self.qdrant(app, "monitor_stopped_database_access", "verify")
        for connection in self.observed_connections[before:]:
            connection["observation_expected"] = False
        for rpc in self.sessions:
            rpc.call("harness_status")
        self.probe(app, "mcp_while_monitor_stopped", "mcp_probes.py", "--source-root", "/testsrc",
                   "--qdrant-url", "http://qdrant:6333", "--expect-qdrant", "available",
                   user="op" if self.runtime == "opencode" else None)
        self.docker("start", monitor)
        deadline = time.monotonic() + 20
        while True:
            status = json.loads(self.docker("exec", monitor, "python3", "/opt/awoki-netmon/gateway.py", "status").stdout)
            if status.get("ready") and status.get("proxy_active"):
                break
            assert time.monotonic() < deadline, "monitor recovery deadline"
            time.sleep(0.25)
        self.qdrant(app, "monitor_recovered_database_access", "verify")
        self.observer_integrity("recovered")
        self.record("monitor_outage_preserved_database_and_mcp")

    def metadata(self):
        monitor = self.service_id("awoki-netmon")
        directory = self.output / "monitor-logs"
        directory.mkdir()
        self.docker("cp", monitor + ":/var/log/awoki-network-monitor/.", str(directory))
        rows = [json.loads(line) for path in directory.glob("activity.jsonl*") for line in path.read_text().splitlines()]
        for port in (6333, 6334):
            selected = [row for row in rows if row.get("destination_port") == port and row.get("transport") == "tcp"]
            assert selected and all(row["path"] == "direct" for row in selected), (port, len(selected))
            assert all(row.get("hostname") is None and row.get("process") is None for row in selected)
        # Only phases with a running observer belong in this visibility claim.
        matched = 0
        for connection in self.observed_connections:
            if connection.get("observation_expected", True) is False:
                continue
            relevant = [row for row in rows if row.get("transport") == "tcp" and all(row.get(field) == connection.get(field)
                        for field in ("source_ip", "source_port", "destination_ip", "destination_port"))]
            assert relevant and all(row["path"] == "direct" for row in relevant), "Qdrant tuple missing or misclassified"
            matched += 1
        self.record("qdrant_rest_and_grpc_observed_direct", ports=[6333, 6334], matched_tuples=matched)

    def stale_mcp_sessions(self):
        raw = ["docker", "compose", "-f", str(self.root / self.file),
               "-f", str(self.root / "docker-compose.netmon.yml")]
        for operation in ("restart", "replace"):
            old_owner = self.service_id("awoki-netns")
            if operation == "restart":
                self.docker("stop", old_owner)
                refused = self.run([self.root / ".harness/bin/mcp-docker"], check=False, timeout=30)
                assert refused.returncode != 0 and not refused.stdout.strip()
                assert self.inspect(old_owner)["State"]["Status"] == "exited", "launcher restarted keeper under active clients"
                self.record("stopped_keeper_not_restarted_under_active_clients")
                self.docker("start", old_owner)
            else:
                # Deliberate external replacement bypasses normal launcher reuse.
                self.run([*raw, "up", "-d", "--no-build", "--pull", "never", "--force-recreate", "--no-deps", "awoki-netns"])
            new_owner = self.service_id("awoki-netns")
            assert (new_owner == old_owner) is (operation == "restart")
            self.run([*raw, "up", "-d", "--no-build", "--pull", "never", "--force-recreate", "--no-deps",
                      "--wait", "--wait-timeout", "45", "awoki-netmon"])
            status = json.loads(self.run([self.root / ".harness/bin/awoki-network-monitor", "status", "--runtime", "mcp", "--json"]).stdout)
            assert status["ready"] is False and status["reason"] == "workload_namespace_mismatch", status.get("reason")
            refused = self.run([self.root / ".harness/bin/mcp-docker"], check=False, timeout=30)
            assert refused.returncode != 0 and "reconnect" in refused.stderr.lower()
            assert not refused.stdout.strip(), "stale-session rejection polluted MCP stdout"
            for rpc in self.sessions:
                rpc.call("harness_status")
            self.record(operation + "_stale_sessions_reported_and_new_launch_refused", sessions_not_killed=True,
                        reason=status["reason"], protocol_stdout_clean=True)
            for rpc in self.sessions:
                rpc.close()
            self.sessions = []
            self.session("launcher_after_clients_reconnect_" + operation)
            assert self.inspect(self.app_id())["HostConfig"]["NetworkMode"] == "container:" + new_owner
            owner_ns = self.docker("exec", new_owner, "readlink", "/proc/self/ns/net").stdout.strip()
            client_ns = self.docker("exec", self.app_id(), "readlink", "/proc/self/ns/net").stdout.strip()
            assert client_ns == owner_ns and owner_ns
            self.record(operation + "_stale_session_recovery_uses_current_namespace")
        for rpc in self.sessions:
            rpc.close()
        self.sessions = []
        owner, old_monitor = self.service_id("awoki-netns"), self.service_id("awoki-netmon")
        self.docker("restart", owner)
        status = json.loads(self.run([self.root / ".harness/bin/awoki-network-monitor", "status", "--runtime", "mcp", "--json"]).stdout)
        assert status["ready"] is False, "stale monitor incorrectly ready after same-ID keeper restart"
        self.session("launcher_repairs_monitor_after_same_id_restart")
        monitor = self.service_id("awoki-netmon")
        assert monitor != old_monitor
        owner_ns = self.docker("exec", owner, "readlink", "/proc/self/ns/net").stdout.strip()
        for identity in (monitor, self.app_id()):
            assert self.docker("exec", identity, "readlink", "/proc/self/ns/net").stdout.strip() == owner_ns
        self.record("stale_monitor_recreated_in_current_kernel_namespace")

    def cleanup(self):
        errors = []
        for rpc in self.sessions:
            try:
                rpc.close()
            except Exception as exc:
                errors.append("MCP close failed: " + type(exc).__name__)
        for kind, listing, removal in (("container", ["ps", "-aq"], ["rm", "-f"]),
                                       ("network", ["network", "ls", "-q"], ["network", "rm"]),
                                       ("volume", ["volume", "ls", "-q"], ["volume", "rm"])):
            for identity in self.docker(*listing, "--filter", "label=" + LABEL + "=" + self.project).stdout.split():
                item = json.loads(self.docker(kind, "inspect", identity).stdout)[0]
                labels = item.get("Config", {}).get("Labels", {}) if kind == "container" else item.get("Labels", {})
                assert labels.get(LABEL) == self.project
                result = self.docker(*removal, identity, check=False)
                if result.returncode:
                    errors.append(kind + " cleanup failed")
        self.temporary.cleanup()
        assert not errors, errors
        self.record("owned_resource_cleanup")

    def execute(self):
        try:
            self.setup()
            if self.runtime == "mcp":
                first = self.session("launcher_first_session")
                owner, monitor = self.service_id("awoki-netns"), self.service_id("awoki-netmon")
                self.session("launcher_concurrent_session")
                assert (owner, monitor) == (self.service_id("awoki-netns"), self.service_id("awoki-netmon"))
                first.call("harness_status")
                self.record("concurrent_launch_preserves_existing_session")
            else:
                self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "45", self.service)
                self.ready()
            app = self.app_id()
            if self.runtime == "opencode":
                self.docker("exec", app, "mkdir", "-p", "/testsrc")
                self.docker("cp", str(self.args.source_dir) + "/.", app + ":/testsrc")
            self.copy_probes(app)
            self.topology(app)
            self.qdrant(app, "qdrant_baseline")
            self.probe(app, "mcp_database_available", "mcp_probes.py", "--source-root", "/testsrc",
                       "--qdrant-url", "http://qdrant:6333", "--expect-qdrant", "available",
                       user="op" if self.runtime == "opencode" else None)
            if self.runtime == "opencode":
                self.probe(app, "actual_opencode_cli", "opencode_mcp_probe.py", "--source-root", "/testsrc", user="op")
            self.database_restart(app)
            self.database_new_address(app)
            self.monitor_outage(app)
            self.qdrant(app, "owned_collection_cleanup", "cleanup")
            self.metadata()
            if self.runtime == "mcp":
                self.stale_mcp_sessions()
            assert not any(rpc.invalid for rpc in self.sessions)
        except Exception as exc:
            self.checks.append({"name": "suite_execution", "status": "failed", "error": str(exc)})
        finally:
            try:
                self.cleanup()
            except Exception as exc:
                self.checks.append({"name": "owned_resource_cleanup", "status": "failed", "error": str(exc)})
            report = {"runtime": self.runtime, "project": self.project, "checks": self.checks,
                      "counts": {state: sum(c["status"] == state for c in self.checks) for state in ("passed", "failed", "skipped")},
                      "scope": {"real_qdrant": True, "real_mcp": True, "public_endpoints": [],
                                "credentials": False, "live_data": False, "image_pulls": False}}
            report["status"] = "failed" if report["counts"]["failed"] else "passed"
            (self.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
            print(json.dumps({"status": report["status"], "counts": report["counts"]}), flush=True)
        return int(report["status"] != "passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=["mcp", "opencode"], required=True)
    parser.add_argument("--image", required=True, help="local test image containing the current checkout at /testsrc")
    parser.add_argument("--monitor-image", default="awoki-network-monitor:local")
    parser.add_argument("--qdrant-image", default="qdrant/qdrant:v1.18.2")
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    return Services(parser.parse_args()).execute()


if __name__ == "__main__":
    raise SystemExit(main())
