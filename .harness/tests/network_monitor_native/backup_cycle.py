"""Real backup/restore cycle with synthetic memory, Qdrant and monitor logs.

Uses only cached images, uniquely labeled internal Docker networks and test-owned
workspace binds. The supported backup CLI performs all captures/restores. No live
installation, provider, credential, external endpoint or package download is used.
SIGINT/SIGTERM perform owned-resource cleanup; SIGKILL or host loss cannot run it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

from service_checks import Rpc


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
LABEL = "xyz.awoki.network-monitor-backup-test"
SUMMARY = "Synthetic copper orchard backup continuity observation"
DETAILS = "Backup roundtrip: żółw, 日本語, 🧪. Only disposable fixture data."
CAVEAT = "This is synthetic storage transport evidence."
PROJECT = "backup-cycle-fixture"
SESSION = "backup-cycle-session"


def file_hashes(directory):
    if not directory.exists():
        return {}
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class BackupCycle:
    def __init__(self, args):
        self.args = args
        self.output = args.output_dir.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.identity = "backup-" + uuid.uuid4().hex[:12]
        # Docker Desktop may lack macOS Documents access even when the agent
        # can write evidence there. All binds use a separate private test root.
        self.runtime_parent = Path(tempfile.mkdtemp(prefix="awoki-backup-cycle-", dir=args.work_dir)).resolve()
        self.roots = {name: self.runtime_parent / name for name in ("source", "full-restore", "portable-restore")}
        self.projects = {name: "awoki-" + self.identity + "-" + name for name in self.roots}
        self.checks = []
        self.sessions = []
        self.cleaning = False
        self.record_id = ""
        self.prefix = "nm_" + uuid.uuid4().hex[:16]
        self.source_snapshot = None
        self.base_env = {key: os.environ[key] for key in (
            "PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_CONFIG_HOME") if key in os.environ}

    def environment(self, name):
        root = self.roots[name]
        return dict(self.base_env, AWOKI_ROOT=str(root), HARNESS_ROOT=str(root),
                    AWOKI_COMPOSE_PROJECT_NAME=self.projects[name], AWOKI_MODE="container-opencode",
                    AWOKI_GLOBAL_ROOT=str(root / ".awoki-global"),
                    AWOKI_GLOBAL_SKILLS_DIR=str(root / ".awoki-global/skills"),
                    AWOKI_EMBEDDING_PROVIDER="hash", AWOKI_EMBEDDING_MODEL="synthetic-local-hash",
                    AWOKI_EMBEDDING_DEPLOYMENT_ID="awoki-synthetic-hash-v1",
                    AWOKI_ALLOW_HASH_EMBEDDINGS="1", AWOKI_VECTOR_SIZE="64", AWOKI_RERANK_ENABLED="0",
                    AWOKI_QDRANT_COLLECTION="backup_synthetic_memory_64",
                    AWOKI_QDRANT_IMAGE=self.args.qdrant_image,
                    AWOKI_QDRANT_HOST_URL="http://127.0.0.1:1", AWOKI_QDRANT_WAIT_SECONDS="15")

    def run(self, command, *, name="source", timeout=120, check=True):
        result = subprocess.run(list(map(str, command)), cwd=self.roots[name], env=self.environment(name),
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f"{Path(command[0]).name} exited {result.returncode}: {result.stderr[-1800:]}")
        return result

    def docker(self, *args, name="source", **kwargs):
        return self.run(["docker", *args], name=name, **kwargs)

    def compose(self, *args, name="source", **kwargs):
        root = self.roots[name]
        return self.run([root / ".harness/bin/awoki-compose", "-f", root / "docker-compose.yml", *args], name=name, **kwargs)

    def backup(self, label, *args, name="source", expected_error=None):
        result = self.run([self.roots[name] / ".harness/bin/awoki-backup", *args], name=name,
                          check=False, timeout=180)
        (self.output / (label + ".stdout.json")).write_text(result.stdout)
        (self.output / (label + ".stderr.log")).write_text(result.stderr)
        if expected_error is not None:
            assert result.returncode != 0 and expected_error.lower() in result.stderr.lower(), (label, result.returncode, result.stderr)
            self.record(label, refused=True, exit_code=result.returncode)
            return None
        assert result.returncode == 0, (label, result.stderr)
        return json.loads(result.stdout)

    def record(self, name, **details):
        row = {"name": name, "status": "passed", "details": details}
        self.checks.append(row)
        print(json.dumps(row), flush=True)

    def inspect(self, identity, kind="container"):
        row = json.loads(self.docker(kind, "inspect", identity).stdout)[0]
        labels = row.get("Config", {}).get("Labels", {}) if kind == "container" else row.get("Labels", {})
        assert labels.get(LABEL) == self.identity, "test resource ownership mismatch"
        return row

    def ids(self, *, name=None, active=False):
        command = ["ps", "-q" if active else "-aq", "--filter", "label=" + LABEL + "=" + self.identity]
        if name:
            command += ["--filter", "label=com.docker.compose.project=" + self.projects[name]]
        return self.docker(*command).stdout.split()

    def service_id(self, service, name="source"):
        found = self.compose("ps", "-a", "-q", service, name=name).stdout.split()
        assert len(found) == 1, (service, len(found))
        return self.inspect(found[0])["Id"]

    def app_id(self, name="source"):
        found = [identity for identity in self.ids(name=name, active=True)
                 if self.inspect(identity)["Config"]["Labels"].get("com.docker.compose.service") == "awoki-mcp"]
        assert len(found) == 1, (name, len(found))
        return found[0]

    def copy_source(self, target):
        target.mkdir(parents=True)
        listing = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                                 cwd=ROOT, env=self.base_env, check=True, capture_output=True).stdout
        excluded = (".harness/state/", ".harness/index/", ".harness/artifacts/", ".harness/memory/", ".harness/tmp/")
        for raw in listing.split(b"\0"):
            if not raw:
                continue
            relative = raw.decode()
            if not (relative.startswith(".harness/") or relative == "init-awoki.sh"):
                continue
            if relative.startswith(excluded) or relative == ".harness/notes.md" or "__pycache__" in relative:
                continue
            source = ROOT / relative
            if source.is_file() and not source.is_symlink():
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        (target / ".harness/manifest.json").write_text(json.dumps({
            "harness_version": "synthetic-backup-cycle", "active_project_id": "__auto__"}))
        for filename in ("docker-compose.netmon.yml", "docker-compose.opencode.netmon.yml"):
            text = (ROOT / filename).read_text().replace("image: awoki-network-monitor:local", "image: " + self.args.monitor_image)
            (target / filename).write_text(text)

    def compose_model(self, name):
        root = self.roots[name]
        labels = {LABEL: self.identity}
        clean = ["/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp",
                 "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "PYTHONPATH=/testsrc/.harness:/testsrc",
                 "AWOKI_ROOT=/fixture", "HARNESS_ROOT=/fixture", "AWOKI_MODE=docker",
                 "AWOKI_GLOBAL_ROOT=/fixture/.awoki-global", "AWOKI_GLOBAL_SKILLS_DIR=/fixture/.awoki-global/skills",
                 "AWOKI_QDRANT_URL=http://qdrant:6333", "AWOKI_QDRANT_COLLECTION=backup_synthetic_memory_64",
                 "AWOKI_EMBEDDING_PROVIDER=hash", "AWOKI_EMBEDDING_MODEL=synthetic-local-hash",
                 "AWOKI_EMBEDDING_DEPLOYMENT_ID=awoki-synthetic-hash-v1",
                 "AWOKI_ALLOW_HASH_EMBEDDINGS=1", "AWOKI_VECTOR_SIZE=64", "AWOKI_RERANK_ENABLED=0"]
        app = {"image": self.args.image, "pull_policy": "never", "labels": labels,
               "working_dir": "/fixture", "stdin_open": True, "tty": False,
               "entrypoint": clean, "command": ["python3", "/testsrc/.harness/server.py"],
               "volumes": [{"type": "bind", "source": str(root), "target": "/fixture"}],
               "networks": ["awoki-data", "awoki-egress"], "mem_limit": "1g", "pids_limit": 128,
               "security_opt": ["no-new-privileges:true"], "depends_on": {"qdrant": {"condition": "service_started"}}}
        qdrant = {"image": self.args.qdrant_image, "pull_policy": "never", "labels": labels,
                  "environment": {"QDRANT__TELEMETRY_DISABLED": "true"}, "networks": ["awoki-data"],
                  "volumes": [{"type": "bind", "source": str(root / "data/qdrant"), "target": "/qdrant/storage"}],
                  "mem_limit": "512m", "pids_limit": 128}
        monitor = {"image": self.args.monitor_image, "pull_policy": "never", "labels": labels,
                   "mem_limit": "512m", "pids_limit": 128}
        keeper = {"image": self.args.monitor_image, "pull_policy": "never", "labels": labels,
                  "mem_limit": "64m", "pids_limit": 16}
        networks = {key: {"internal": True, "labels": labels} for key in ("awoki-data", "awoki-egress")}
        # Keep the Qdrant image on its ordinary YAML line so the supported backup
        # reader records the exact cached image reference and identity.
        for service, filename in (("awoki-mcp", "docker-compose.yml"),
                                  ("awoki-opencode-ssh", "docker-compose.opencode.yml")):
            lines = ["name: " + self.projects[name], "services:"]
            for key, value in {"qdrant": qdrant, "awoki-netmon": monitor, "awoki-netns": keeper, service: app}.items():
                lines.append("  " + key + ":")
                lines.extend("    " + field + ": " + json.dumps(item) for field, item in value.items())
            lines += ["networks: " + json.dumps(networks),
                      "volumes: " + json.dumps({"awoki_network_monitor_logs": {"labels": labels}})]
            (root / filename).write_text("\n".join(lines) + "\n")

    def setup(self):
        for root in self.roots.values():
            self.copy_source(root)
        for name in self.roots:
            self.compose_model(name)
        image_ids = {}
        for image in (self.args.image, self.args.monitor_image, self.args.qdrant_image,
                      "awoki-mcp:latest", "awoki-network-monitor:local"):
            image_ids[image] = json.loads(self.docker("image", "inspect", image).stdout)[0]["Id"]
        sources = (".harness/backup.py", ".harness/network_monitor_archive.py", ".harness/check_network_monitor_compose.py",
                   ".harness/bin/awoki-backup", ".harness/bin/awoki-compose", ".harness/bin/awoki-network-monitor",
                   ".harness/bin/mcp-docker", ".harness/bin/init-layout", ".harness/bin/prepare-qdrant-storage",
                   ".harness/bin/wait-qdrant", "init-awoki.sh", ".harness/tests/network_monitor_native/backup_cycle.py",
                   ".harness/tests/network_monitor_native/qdrant_probes.py", ".harness/tests/network_monitor_native/service_checks.py")
        fingerprints = {name: hashlib.sha256((self.roots["source"] / name).read_bytes()).hexdigest() for name in sources}
        (self.output / "tested_source_sha256.json").write_text(json.dumps({"files": fingerprints, "images": image_ids}, indent=2, sort_keys=True) + "\n")
        self.run([self.roots["source"] / "init-awoki.sh"])
        (self.roots["source"] / ".network-monitor").mkdir()
        (self.roots["source"] / ".network-monitor/mode").write_text("monitor\n")
        self.record("fixture_roots_images_and_layout_ready", provider_calls_requested=False)

    def session(self, label, name="source", offline=False):
        root = self.roots[name]
        if offline:
            command = ["docker", "run", "--rm", "-i", "--pull=never", "--network", "none",
                       "--cap-drop", "ALL", "--label", LABEL + "=" + self.identity,
                       "--memory", "1g", "--pids-limit", "128", "--mount", f"type=bind,source={root},target=/fixture",
                       "--entrypoint", "/usr/bin/env", self.args.image, "-i", "PATH=/usr/local/bin:/usr/bin:/bin",
                       "HOME=/tmp", "PYTHONPATH=/testsrc/.harness:/testsrc", "AWOKI_ROOT=/fixture", "HARNESS_ROOT=/fixture",
                       "AWOKI_GLOBAL_ROOT=/fixture/.awoki-global", "AWOKI_MODE=local", "AWOKI_EMBEDDING_PROVIDER=hash",
                       "AWOKI_EMBEDDING_MODEL=synthetic-local-hash", "AWOKI_ALLOW_HASH_EMBEDDINGS=1",
                       "AWOKI_EMBEDDING_DEPLOYMENT_ID=awoki-synthetic-hash-v1",
                       "AWOKI_VECTOR_SIZE=64", "AWOKI_RERANK_ENABLED=0", "AWOKI_DISABLE_QDRANT=1",
                       "python3", "-u", "/testsrc/.harness/server.py"]
        else:
            command = [str(root / ".harness/bin/mcp-docker")]
        rpc = Rpc(command, self.environment(name), root, self.output / (label + "-stderr.log"))
        self.sessions.append(rpc)
        details = rpc.initialize()
        self.record(label, **details)
        return rpc

    def close_session(self, rpc):
        try:
            rpc.close()
        finally:
            if rpc in self.sessions:
                self.sessions.remove(rpc)

    def seed_memory(self, rpc):
        opened = rpc.call("project_open", {"name": PROJECT, "create_if_missing": True, "session_id": SESSION})
        assert opened["status"] == "created"
        saved = rpc.call("project_capture", {"summary": SUMMARY, "details": DETAILS,
                         "uncertainty": [CAVEAT], "session_id": SESSION})
        assert saved["status"] == "captured"
        self.record_id = saved["id"]
        indexed = rpc.call("project_index", {"name": PROJECT, "include_artifacts": False,
                                           "include_code": False, "include_qdrant": True})
        vector = indexed.get("qdrant", {})
        assert vector.get("status") == "indexed" and vector.get("document_count", 0) > 0
        assert vector.get("collection") == "backup_synthetic_memory_64"
        self.record("canonical_memory_and_actual_hash_vectors_seeded", record_id=self.record_id,
                    documents_indexed=vector["document_count"], remote_embeddings=False)

    def recall_memory(self, rpc, label, require_vectors=False):
        opened = rpc.call("project_open", {"name": PROJECT, "session_id": SESSION})
        assert opened.get("project_id") == PROJECT
        result = rpc.call("project_search", {"record_ids": [self.record_id], "session_id": SESSION})
        rows = result.get("records", [])
        assert len(rows) == 1
        assert (rows[0]["summary"], rows[0]["details"], rows[0]["uncertainty"]) == (SUMMARY, DETAILS, [CAVEAT])
        search = rpc.call("project_search", {"query": "copper orchard backup", "session_id": SESSION})
        assert any(row.get("record_id") == self.record_id for row in search.get("project_hits", []))
        self.record(label, exact_memory=True, unicode_and_caveat_preserved=True, memory_query=True)
        if require_vectors:
            search = rpc.call("project_search", {"query": "copper orchard backup", "session_id": SESSION})
            retrieval = search.get("retrieval", {})
            (self.output / (label + "-retrieval.json")).write_text(json.dumps(retrieval, indent=2, sort_keys=True) + "\n")
            assert retrieval.get("qdrant", {}).get("project_current") is True, (label, retrieval)
            self.record(label + "_vectors", restored_snapshot_current=True, local_hash_vectors=True)

    def indexed_snapshot(self, name):
        root = self.roots[name]
        manifest_path = root / ("workspace/projects/" + PROJECT + "/index/manifests/project-index.json")
        manifest = json.loads(manifest_path.read_text())
        backend = manifest.get("backends", {}).get("qdrant", {})
        assert backend.get("status") == "indexed", (name, backend)
        assert backend.get("document_set_hash") == manifest.get("document_set_hash"), (name, "Qdrant document set differs")
        included = {}
        for row in manifest.get("included", []):
            relative = row.get("path", "")
            if relative.startswith("workspace/"):
                digest = hashlib.sha256((root / relative).read_bytes()).hexdigest()
                assert digest == row.get("content_hash"), (name, "indexed document changed", relative)
                included[relative] = digest
        assert included, "snapshot has no indexed project documents"
        continuity = root / ("workspace/projects/" + PROJECT + "/memory/continuity.jsonl")
        return {"manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                "indexed_files": included, "document_set_hash": manifest["document_set_hash"],
                "continuity_sha256": hashlib.sha256(continuity.read_bytes()).hexdigest()}

    def freeze_source_snapshot(self, rpc):
        # Opening a project updates HANDOFF's changes-since-previous section.
        # Explicitly index after the last reopen, then prove its exact source
        # bytes and backend currency before stopping writers for the capture.
        result = rpc.call("project_index", {"name": PROJECT, "include_artifacts": False,
                                            "include_code": False, "include_qdrant": True})
        assert result.get("qdrant", {}).get("status") == "indexed"
        search = rpc.call("project_search", {"query": "copper orchard backup", "session_id": SESSION})
        retrieval = search.get("retrieval", {})
        (self.output / "source_before_capture_retrieval.json").write_text(json.dumps(retrieval, indent=2, sort_keys=True) + "\n")
        assert retrieval.get("qdrant", {}).get("project_current") is True, retrieval
        self.source_snapshot = self.indexed_snapshot("source")
        (self.output / "source_before_capture_snapshot.json").write_text(json.dumps(self.source_snapshot, indent=2, sort_keys=True) + "\n")
        self.record("source_index_current_and_exact_before_shutdown", indexed_files=len(self.source_snapshot["indexed_files"]))

    def qdrant(self, phase, label, name="source"):
        app = self.app_id(name)
        self.docker("cp", str(HERE / "qdrant_probes.py"), app + ":/tmp/qdrant_probes.py")
        result = self.docker("exec", app, "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp",
                             "python3", "/tmp/qdrant_probes.py", "--host", "qdrant", "--prefix", self.prefix,
                             "--phase", phase, check=False)
        (self.output / (label + ".json")).write_text(result.stdout)
        (self.output / (label + ".stderr.log")).write_text(result.stderr)
        report = json.loads(result.stdout)
        assert report.get("checks"), "Qdrant probe returned no checks"
        for row in report["checks"]:
            self.checks.append(dict(row, name=label + "." + row["name"]))
        assert result.returncode == 0 and all(row["status"] == "passed" for row in report["checks"])

    def ensure_internal(self, name="source"):
        for identity in self.ids(name=name):
            row = self.inspect(identity)
            assert not row["HostConfig"].get("PortBindings"), "fixture published a host port"
            for network in row["NetworkSettings"]["Networks"]:
                if network == "none":
                    continue
                value = self.inspect(network, "network")
                assert value["Internal"], "fixture network is not internal"
        self.record(name + "_internal_only_no_host_ports")

    def stopped(self, name="source"):
        active = [identity for identity in self.ids(name=name)
                  if self.inspect(identity)["State"]["Status"] not in ("exited", "dead")]
        assert not active, "test services remain active"

    def active_refusals_and_full_capture(self, rpc):
        out = self.output / "archives"
        self.backup("full_running_refused", "create", "--mode", "full", "--output-dir", out / "running", expected_error="running")
        self.backup("portable_running_refused", "create", "--mode", "portable", "--output-dir", out / "portable-running", expected_error="running")
        self.close_session(rpc)
        self.compose("stop", "awoki-netmon", "awoki-netns")
        qdrant = self.service_id("qdrant")
        self.docker("pause", qdrant)
        assert self.inspect(qdrant)["State"]["Status"] == "paused"
        self.backup("full_paused_qdrant_refused", "create", "--mode", "full", "--output-dir", out / "paused", expected_error="Qdrant")
        first = self.backup("full_stop_paused_capture", "create", "--mode", "full", "--output-dir", out / "paused-stopped", "--stop-containers")
        assert first["verified"] and first["containers_stopped"]
        self.stopped()
        self.record("full_capture_unpaused_stopped_and_verified", archive=first["archive"])
        manual = self.run([self.roots["source"] / ".harness/bin/awoki-network-monitor", "export", "--runtime", "mcp", "--json"])
        (self.output / "manual_monitor_log_export.json").write_text(manual.stdout)
        exported = json.loads(manual.stdout)
        assert exported.get("status") == "exported", exported
        self.record("manual_cli_monitor_log_export_after_stop", status=exported["status"])
        rpc = self.session("oneoff_refusal_mcp_session")
        self.recall_memory(rpc, "source_memory_after_paused_capture", require_vectors=True)
        self.freeze_source_snapshot(rpc)
        self.compose("stop", "qdrant", "awoki-netmon", "awoki-netns")
        active = self.ids(name="source", active=True)
        assert len(active) == 1 and self.inspect(active[0])["Config"]["Labels"].get("com.docker.compose.oneoff") == "True"
        rpc.call("harness_status")
        self.backup("full_oneoff_only_refused", "create", "--mode", "full", "--output-dir", out / "oneoff", expected_error="quiescence")
        self.backup("restore_oneoff_only_refused", "restore", first["archive"], expected_error="running")
        full = self.backup("full_stop_oneoff_capture", "create", "--mode", "full", "--output-dir", out / "full", "--stop-containers")
        self.close_session(rpc)
        self.stopped()
        assert self.indexed_snapshot("source") == self.source_snapshot, "source changed while capturing backup"
        assert full["verified"] and full["containers_stopped"]
        verified = self.backup("full_verify", "verify", full["archive"])
        assert verified["status"] == "verified" and verified["sha256"] == full["sha256"]
        self.record("full_backup_oneoff_stopped_and_verified", archive=full["archive"], sha256=full["sha256"])
        return Path(full["archive"])

    def archived_logs(self):
        hashes = file_hashes(self.roots["source"] / ".network-monitor/archives")
        assert any(name.endswith("activity.log") for name in hashes), "readable monitor logs were not archived"
        assert any(name.endswith("activity.jsonl") for name in hashes), "JSON monitor logs were not archived"
        (self.output / "expected_monitor_log_sha256.json").write_text(json.dumps(hashes, indent=2, sort_keys=True) + "\n")
        self.record("full_backup_saved_actual_monitor_log_history", files=len(hashes))
        return hashes

    def monitor_volumes(self, name):
        found = self.docker("volume", "ls", "-q", "--filter", "label=com.docker.compose.project=" + self.projects[name],
                            "--filter", "label=com.docker.compose.volume=awoki_network_monitor_logs").stdout.split()
        for volume in found:
            value = self.inspect(volume, "volume")
            assert value["Labels"]["com.docker.compose.project"] == self.projects[name]
            assert value["Labels"]["com.docker.compose.volume"] == "awoki_network_monitor_logs"
        return found

    def private_monitor_history(self, root, label):
        parent = root / ".network-monitor"
        archives = parent / "archives"
        directories = [parent, archives, *(path for path in archives.rglob("*") if path.is_dir())]
        files = [parent / "mode", *(path for path in archives.rglob("*") if path.is_file())]
        assert all(path.stat().st_mode & 0o777 == 0o700 for path in directories), "restored monitor directory is not private"
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in files), "restored monitor file is not private"
        self.record(label, directories_0700=len(directories), files_0600=len(files))

    def restore_full(self, archive, expected_logs):
        restored = self.backup("full_restore", "restore", archive, name="full-restore")
        assert restored["status"] == "restored" and restored["reindex"]["mode"] == "none"
        root = self.roots["full-restore"]
        assert (root / ".network-monitor/mode").read_text() == "monitor\n"
        assert file_hashes(root / ".network-monitor/archives") == expected_logs
        self.record("full_restore_mode_and_exact_log_history", log_files=len(expected_logs))
        self.private_monitor_history(root, "full_restore_monitor_history_private")
        assert self.source_snapshot is not None
        assert self.indexed_snapshot("full-restore") == self.source_snapshot, "restored at-rest index or canonical bytes changed"
        self.record("full_restore_exact_index_and_canonical_snapshot_before_open")
        source_volumes = self.monitor_volumes("source")
        assert len(source_volumes) == 1
        assert self.monitor_volumes("full-restore") == [], "destination already has an active-log volume"
        self.record("full_restore_has_no_preexisting_log_volume")
        rpc = self.session("full_restore_real_mcp_started", name="full-restore")
        self.ensure_internal("full-restore")
        self.qdrant("verify", "full_restore_qdrant_points", name="full-restore")
        self.recall_memory(rpc, "full_restore_canonical_and_lexical", require_vectors=True)
        monitor = self.service_id("awoki-netmon", name="full-restore")
        destination_volumes = self.monitor_volumes("full-restore")
        assert len(destination_volumes) == 1 and destination_volumes[0] not in source_volumes
        mounts = self.inspect(monitor)["Mounts"]
        log_mounts = [item for item in mounts if item["Destination"] == "/var/log/awoki-network-monitor"]
        assert len(log_mounts) == 1 and log_mounts[0]["Type"] == "volume" and log_mounts[0]["Name"] == destination_volumes[0]
        assert all(item["Type"] != "bind" for item in mounts), "restored monitor unexpectedly mounts saved host history"
        status = json.loads(self.docker("exec", monitor, "python3", "/opt/awoki-netmon/gateway.py", "status").stdout)
        assert status.get("ready") and status.get("proxy_active") and status.get("collector_healthy")
        self.record("full_restore_monitor_fresh_and_ready", active_monitor_healthy=True, historical_logs_separate=True)
        self.close_session(rpc)
        self.compose("down", name="full-restore")
        self.stopped("full-restore")
        self.backup("full_restore_overwrite_refused", "restore", archive, name="full-restore", expected_error="overwrite")
        assert file_hashes(root / ".network-monitor/archives") == expected_logs

    def integrity_refusal(self, archive):
        corrupt = self.output / "corrupted-archive.tar.gz"
        data = bytearray(archive.read_bytes())
        data[len(data) // 2] ^= 0x01
        corrupt.write_bytes(data)
        shutil.copy2(Path(str(archive) + ".sha256"), Path(str(corrupt) + ".sha256"))
        self.backup("corrupt_backup_verify_refused", "verify", corrupt, expected_error="SHA-256 mismatch")
        self.backup("corrupt_backup_restore_refused", "restore", corrupt, name="portable-restore", expected_error="SHA-256 mismatch")
        assert not (self.roots["portable-restore"] / "workspace").exists()
        self.record("corrupt_archive_left_destination_untouched")

    def portable_restore(self, expected_logs):
        portable = self.backup("portable_capture", "create", "--mode", "portable", "--output-dir", self.output / "archives/portable")
        assert portable["verified"]
        archive = Path(portable["archive"])
        archive_input = self.runtime_parent / "portable-archive-input"
        archive_input.mkdir()
        shutil.copy2(archive, archive_input / archive.name)
        shutil.copy2(Path(str(archive) + ".sha256"), archive_input / (archive.name + ".sha256"))
        root = self.roots["portable-restore"]
        self.stopped()
        self.stopped("portable-restore")
        # The host has proven Docker quiescence. This fresh image has all runtime
        # Python dependencies but no Docker socket/CLI and no network; automatic
        # lexical rebuilding cannot contact a provider or another installation.
        command = ["run", "--rm", "--pull=never", "--network", "none", "--cap-drop", "ALL",
                   "--label", LABEL + "=" + self.identity, "--memory", "1g", "--pids-limit", "128",
                   "--mount", f"type=bind,source={root},target=/fixture",
                   "--mount", f"type=bind,source={archive_input},target=/archives,readonly",
                   "--workdir", "/fixture", "--entrypoint", "/usr/bin/env", self.args.image,
                   "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "AWOKI_ROOT=/fixture",
                   "HARNESS_ROOT=/fixture", "AWOKI_GLOBAL_ROOT=/fixture/.awoki-global",
                   "AWOKI_GLOBAL_SKILLS_DIR=/fixture/.awoki-global/skills", "AWOKI_MODE=container-opencode",
                   "AWOKI_EMBEDDING_PROVIDER=hash", "AWOKI_EMBEDDING_MODEL=synthetic-local-hash",
                   "AWOKI_EMBEDDING_DEPLOYMENT_ID=awoki-synthetic-hash-v1",
                   "AWOKI_ALLOW_HASH_EMBEDDINGS=1", "AWOKI_VECTOR_SIZE=64", "AWOKI_RERANK_ENABLED=0",
                   "AWOKI_DISABLE_QDRANT=1", "python3", "/fixture/.harness/backup.py", "restore",
                   "/archives/" + archive.name, "--reindex", "auto"]
        result = self.docker(*command, timeout=180, check=False)
        (self.output / "portable_restore.stdout.json").write_text(result.stdout)
        (self.output / "portable_restore.stderr.log").write_text(result.stderr)
        assert result.returncode == 0, ("portable_restore", result.returncode, result.stderr[-1800:])
        restored = json.loads(result.stdout)
        assert restored["status"] == "restored", restored.get("reindex")
        assert restored["reindex"]["mode"] == "lexical" and restored["reindex"]["status"] == "indexed"
        assert restored["reindex"]["project_count"] == 1
        assert (root / ".network-monitor/mode").read_text() == "monitor\n"
        assert file_hashes(root / ".network-monitor/archives") == expected_logs
        assert not any(path.is_file() for path in (root / "data/qdrant").rglob("*")), "portable copied raw Qdrant"
        self.private_monitor_history(root, "portable_restore_monitor_history_private")
        self.record("portable_restore_automatic_lexical_rebuild", projects=1, network="none", provider_calls=False,
                    mode_preserved=True, historical_log_files=len(expected_logs), raw_qdrant_excluded=True)
        rpc = self.session("portable_restore_offline_mcp", name="portable-restore", offline=True)
        self.recall_memory(rpc, "portable_restore_memory_and_search")
        self.close_session(rpc)

    def cleanup(self):
        self.cleaning = True
        errors = []
        for rpc in self.sessions[:]:
            try:
                self.close_session(rpc)
            except Exception as exc:
                errors.append("MCP close: " + type(exc).__name__)
        for kind, listing, removal in (("container", ["ps", "-aq"], ["rm", "-f"]),
                                       ("network", ["network", "ls", "-q"], ["network", "rm"]),
                                       ("volume", ["volume", "ls", "-q"], ["volume", "rm"])):
            try:
                ids = self.docker(*listing, "--filter", "label=" + LABEL + "=" + self.identity).stdout.split()
            except Exception as exc:
                errors.append(kind + " enumeration: " + type(exc).__name__)
                continue
            for identity in ids:
                try:
                    row = self.inspect(identity, kind)
                    if kind == "container" and row["State"].get("Paused"):
                        self.docker("unpause", identity)
                    self.docker(*removal, identity)
                except Exception as exc:
                    errors.append(kind + " cleanup: " + type(exc).__name__)
        assert not errors, errors
        self.record("owned_docker_resources_removed_test_data_retained")

    def execute(self):
        started = time.monotonic()
        try:
            self.setup()
            rpc = self.session("source_real_mcp_started")
            self.ensure_internal()
            self.seed_memory(rpc)
            self.qdrant("seed", "source_qdrant_seed")
            archive = self.active_refusals_and_full_capture(rpc)
            expected_logs = self.archived_logs()
            self.restore_full(archive, expected_logs)
            self.integrity_refusal(archive)
            self.portable_restore(expected_logs)
        except Exception as exc:
            self.checks.append({"name": "backup_cycle_execution", "status": "failed", "error": str(exc)})
            (self.output / "failure_traceback.txt").write_text(traceback.format_exc())
        finally:
            try:
                self.cleanup()
            except Exception as exc:
                self.checks.append({"name": "owned_resource_cleanup", "status": "failed", "error": str(exc)})
        report = {"identity": self.identity, "checks": self.checks, "duration_seconds": round(time.monotonic() - started, 3),
                  "source_root": str(self.roots["source"]), "fixture_roots": {key: str(value) for key, value in self.roots.items()},
                  "provider_calls_requested": False, "real_qdrant": True, "real_stdio_mcp": True,
                  "passed": sum(row["status"] == "passed" for row in self.checks),
                  "failed": sum(row["status"] != "passed" for row in self.checks)}
        (self.output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(json.dumps({key: report[key] for key in ("passed", "failed", "duration_seconds")}), flush=True)
        return 1 if report["failed"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--image", required=True, help="already cached Awoki image containing /testsrc and runtime dependencies")
    parser.add_argument("--monitor-image", default="awoki-network-monitor:local")
    parser.add_argument("--qdrant-image", default="qdrant/qdrant:v1.18.2")
    parser.add_argument("--work-dir", type=Path, default=Path("/private/tmp") if sys.platform == "darwin" else Path(tempfile.gettempdir()),
                        help="Docker-accessible parent for private synthetic runtime directories")
    cycle = BackupCycle(parser.parse_args())
    previous = {}

    def interrupted(signum, _frame):
        if not cycle.cleaning:
            raise InterruptedError("test interrupted by signal " + str(signum))

    for kind in (signal.SIGINT, signal.SIGTERM):
        previous[kind] = signal.signal(kind, interrupted)
    try:
        return cycle.execute()
    finally:
        for kind, handler in previous.items():
            signal.signal(kind, handler)


if __name__ == "__main__":
    raise SystemExit(main())
