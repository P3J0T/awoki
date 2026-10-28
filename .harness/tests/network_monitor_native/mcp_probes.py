"""Real stdio MCP checks against disposable Awoki state.

Run inside a credential-free test container, optionally with a disposable Qdrant
on its internal network. The installed MCP SDK talks to the actual Awoki server;
no provider call, production project or live collection is used. Hash vectors
exercise storage transport only, and do not measure semantic retrieval quality.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import timedelta
import importlib.metadata
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid


class ProbeFailure(Exception):
    """Static diagnostic code safe to include in a test report."""


def fixture_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise argparse.ArgumentTypeError("use an unauthenticated internal HTTP Qdrant URL")
    try:
        address = ipaddress.ip_address(parsed.hostname)
        if not address.is_private or address.is_unspecified or address.is_multicast:
            raise ValueError
    except ValueError:
        # A single-label Docker service alias cannot be a public DNS hostname.
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,62}", parsed.hostname):
            raise argparse.ArgumentTypeError("Qdrant must be a private test IP or Docker service alias") from None
    try:
        if parsed.port is None:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError("Qdrant URL must include a valid explicit port") from None
    return value.rstrip("/")


def require(condition: bool, code: str) -> None:
    if not condition:
        raise ProbeFailure(code)


def tool_payload(result) -> dict:
    require(not result.isError, "unexpected_tool_error")
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for item in result.content:
        if getattr(item, "type", "") == "text":
            try:
                value = json.loads(item.text)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                return value
    raise ProbeFailure("tool_did_not_return_json_object")


class MCPProbes:
    def __init__(self, args, root: Path):
        self.args = args
        self.root = root
        self.checks = []
        self.record_id = ""
        self.collection = "netmon_mcp_" + uuid.uuid4().hex
        self.session_a = "netmon-mcp-session-a"
        self.session_b = "netmon-mcp-session-b"
        self.project_a = "netmon-mcp-alpha"
        self.project_b = "netmon-mcp-bravo"
        self.summary = "Synthetic amber bridge transport observation"
        # Canonical continuity trims outer whitespace. Keep the fixture already
        # normalized so exact equality tests transport/storage, not that policy.
        self.details = "Unicode roundtrip: żółw, 日本語, 🧪.\n" + " ".join(["Synthetic local-only detail."] * 35)
        self.caveat = "Only the disposable fixture was checked."
        self.calls = 0
        self.stderr_bytes = 0
        self.protocol_versions = []
        self.tool_count = 0

    async def run(self, name, operation):
        started = time.monotonic()
        try:
            details = await operation() or {}
            row = {"name": name, "status": "passed", "details": details}
        except ProbeFailure as exc:
            row = {"name": name, "status": "failed", "error": str(exc)}
        except Exception as exc:
            row = {"name": name, "status": "failed", "error": type(exc).__name__}
        row["duration_seconds"] = round(time.monotonic() - started, 3)
        self.checks.append(row)

    async def call(self, session, name, arguments=None):
        self.calls += 1
        return await session.call_tool(name, arguments or {})

    async def payload(self, session, name, arguments=None):
        return tool_payload(await self.call(session, name, arguments))

    def server_parameters(self):
        from mcp import StdioServerParameters

        source = self.args.source_root.resolve()
        require((source / ".harness/server.py").is_file(), "actual_server_source_missing")
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
            "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(source / ".harness") + os.pathsep + str(source),
            "AWOKI_ROOT": str(self.root), "HARNESS_ROOT": str(self.root),
            "AWOKI_GLOBAL_ROOT": str(self.root / "global"),
            "AWOKI_GLOBAL_SKILLS_DIR": str(self.root / "global-skills"),
            "AWOKI_MODE": "local", "AWOKI_EMBEDDING_PROVIDER": "hash",
            "AWOKI_EMBEDDING_MODEL": "synthetic-local-hash", "AWOKI_VECTOR_SIZE": "64",
            "AWOKI_RERANK_ENABLED": "0", "AWOKI_DISABLE_QDRANT": "0" if self.args.qdrant_url else "1",
            "AWOKI_QDRANT_URL": self.args.qdrant_url or "http://127.0.0.1:6333",
            "AWOKI_QDRANT_COLLECTION": self.collection,
        }
        # The SDK inherits a small default environment. env -i makes this
        # explicit allowlist authoritative even if the caller has credentials.
        env_command = shutil.which("env")
        require(bool(env_command), "env_executable_unavailable")
        return StdioServerParameters(
            command=env_command,
            args=["-i", *(f"{key}={value}" for key, value in env.items()),
                  sys.executable, "-u", str(source / ".harness/server.py")],
            cwd=str(self.root),
        )

    async def initialize(self, session):
        result = await session.initialize()
        require(result.serverInfo.name == "awoki", "unexpected_mcp_server")
        require(result.capabilities.tools is not None, "mcp_tools_capability_missing")
        self.protocol_versions.append(result.protocolVersion)
        return {"server": result.serverInfo.name, "protocol_version": result.protocolVersion}

    async def list_tools(self, session):
        result = await session.list_tools()
        names = {tool.name for tool in result.tools}
        needed = {"harness_status", "project_open", "project_capture", "project_search",
                  "project_index", "retrieval_status", "retrieval_probe"}
        require(needed <= names, "required_mcp_tools_missing")
        require(len(names) == len(result.tools), "duplicate_mcp_tool_names")
        self.tool_count = len(names)
        return {"tool_count": self.tool_count, "required_tools_present": True}

    async def status(self, session):
        result = await self.payload(session, "harness_status", {"session_id": self.session_a})
        require(result.get("project_root") == str(self.root), "server_used_wrong_root")
        require(result.get("attached_project") is None, "fresh_session_was_attached")
        return {"disposable_root_verified": True, "unattached_session": True}

    async def retrieval_status(self, session):
        result = await self.payload(session, "retrieval_status")
        require(result.get("network_probe_performed") is False, "passive_status_claimed_network")
        embedding = result.get("embedding", {})
        require(embedding.get("provider") == "hash", "remote_embedding_provider_active")
        require(not embedding.get("auth_configured") and not embedding.get("endpoint_configured"),
                "embedding_credentials_or_endpoint_present")
        require(result.get("rerank", {}).get("enabled") is False, "reranking_enabled")
        return {"local_hash_vectors_only": True, "provider_credentials_absent": True,
                "reranker_disabled": True, "passive_status": True}

    async def qdrant_probe(self, session):
        started = time.monotonic()
        result = await self.payload(session, "retrieval_probe", {
            "probe_qdrant": True, "probe_embedding": False, "probe_reranker": False,
            "timeout_seconds": 1.5,
        })
        expected = self.args.expect_qdrant
        qdrant = result.get("qdrant", {})
        require(result.get("embedding", {}).get("status") == "skipped", "embedding_probe_ran")
        require(result.get("rerank", {}).get("status") == "skipped", "reranker_probe_ran")
        if expected == "available":
            require(qdrant.get("available") is True and qdrant.get("status") == "ok", "qdrant_probe_failed")
        elif expected == "unavailable":
            require(qdrant.get("available") is False and result.get("status") == "degraded",
                    "qdrant_failure_was_not_reported")
        else:
            require(qdrant.get("available") is False and qdrant.get("status") == "disabled",
                    "disabled_qdrant_was_contacted")
        require(time.monotonic() - started < self.args.timeout, "qdrant_probe_exceeded_call_budget")
        return {"expected": expected, "observed": qdrant.get("status"), "provider_probes_skipped": True}

    async def open_project(self, session):
        result = await self.payload(session, "project_open", {
            "name": self.project_a, "create_if_missing": True, "session_id": self.session_a,
        })
        require(result.get("status") == "created" and result.get("project_id") == self.project_a,
                "project_create_failed")
        return {"created": True}

    async def capture(self, session):
        result = await self.payload(session, "project_capture", {
            "summary": self.summary, "details": self.details, "uncertainty": [self.caveat],
            "session_id": self.session_a,
        })
        require(result.get("status") == "captured", "memory_capture_failed")
        self.record_id = result.get("id", "")
        require(self.record_id.startswith("cont_"), "canonical_memory_id_missing")
        return {"canonical_id_returned": True}

    async def recall(self, session):
        require(bool(self.record_id), "capture_dependency_failed")
        result = await self.payload(session, "project_search", {
            "record_ids": [self.record_id], "session_id": self.session_a,
        })
        rows = result.get("records", [])
        require(result.get("status") == "ok" and len(rows) == 1, "exact_memory_recall_failed")
        require(rows[0].get("summary") == self.summary, "memory_summary_changed")
        require(rows[0].get("details") == self.details, "memory_details_changed")
        require(rows[0].get("uncertainty") == [self.caveat], "memory_caveat_lost")
        require("no embedding, reranking or index refresh" in result.get("retrieval", ""),
                "exact_recall_contract_changed")
        return {"unicode_and_multiline_preserved": True, "caveat_preserved": True,
                "exact_recall_local": True}

    async def duplicate(self, session):
        result = await self.payload(session, "project_capture", {
            "summary": self.summary, "details": self.details, "session_id": self.session_a,
        })
        require(result.get("status") == "duplicate" and result.get("id") == self.record_id,
                "duplicate_capture_created_another_record")
        require(result.get("uncertainty") == [self.caveat], "duplicate_capture_erased_caveat")
        return {"same_id": True, "omitted_caveat_preserved": True}

    async def search(self, session, require_vectors=False):
        result = await self.payload(session, "project_search", {
            "query": "amber bridge", "session_id": self.session_a, "limit": 10,
        })
        require(result.get("status") == "ok", "memory_query_failed")
        require(any(row.get("record_id") == self.record_id for row in result.get("project_hits", [])),
                "memory_query_lost_saved_record")
        if require_vectors:
            require(result.get("retrieval", {}).get("qdrant", {}).get("project_current") is True,
                    "qdrant_snapshot_not_current_after_index")
        return {"saved_memory_found": True, "qdrant_snapshot_required": require_vectors}

    async def session_isolation(self, session):
        result = await self.payload(session, "project_capture", {
            "summary": "Unattached synthetic session", "session_id": self.session_b,
        })
        require(result.get("status") == "rejected", "unattached_session_inherited_project")
        opened = await self.payload(session, "project_open", {
            "name": self.project_b, "create_if_missing": True, "session_id": self.session_b,
        })
        require(opened.get("status") == "created", "second_project_create_failed")
        recalled = await self.payload(session, "project_search", {
            "record_ids": [self.record_id], "session_id": self.session_b,
        })
        require(recalled.get("records") == [] and self.record_id in recalled.get("unavailable_ids", []),
                "exact_recall_crossed_project_boundary")
        original = await self.payload(session, "harness_status", {"session_id": self.session_a})
        require(original.get("attached_project") == self.project_a, "second_session_switched_first_project")
        return {"unattached_write_rejected": True, "project_memories_isolated": True,
                "original_attachment_preserved": True}

    async def invalid_call(self, session):
        result = await self.call(session, "netmon_nonexistent_tool")
        require(result.isError, "unknown_tool_not_reported_as_error")
        invalid = await self.call(session, "project_open", {"name": ["wrong_type"]})
        require(invalid.isError, "invalid_arguments_not_reported_as_error")
        result = await self.payload(session, "harness_status", {"session_id": self.session_a})
        require(result.get("attached_project") == self.project_a, "server_failed_after_bad_request")
        return {"unknown_tool_error": True, "argument_validation_error": True, "server_remained_usable": True}

    async def multiplex(self, session):
        results = await asyncio.gather(*(self.payload(session, "harness_status", {
            "session_id": self.session_a if index % 2 == 0 else self.session_b,
        }) for index in range(6)))
        require(all(result.get("attached_project") == (self.project_a if index % 2 == 0 else self.project_b)
                    for index, result in enumerate(results)), "multiplexed_responses_misassociated")
        return {"concurrent_calls": 6, "response_sessions_matched": True}

    async def index_qdrant(self, session):
        result = await self.payload(session, "project_index", {
            "name": self.project_a, "include_artifacts": False,
            "include_code": False, "include_qdrant": True,
        })
        vector = result.get("qdrant", {})
        require(vector.get("status") == "indexed" and vector.get("document_count", 0) > 0,
                "actual_awoki_qdrant_index_failed")
        require(vector.get("collection") == self.collection, "index_used_wrong_collection")
        return {"documents_indexed": vector["document_count"], "isolated_collection": True,
                "local_hash_vectors": True}

    async def connection(self, restart=False):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        with tempfile.TemporaryFile(mode="w+") as stderr:
            try:
                async with stdio_client(self.server_parameters(), errlog=stderr) as (read, write):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=self.args.timeout)) as session:
                        await self.run("mcp_reinitialize" if restart else "mcp_initialize", lambda: self.initialize(session))
                        if restart:
                            await self.run("mcp_memory_survives_process_restart", lambda: self.recall(session))
                            await self.run("mcp_search_survives_process_restart", lambda: self.search(session))
                            return
                        for name, operation in [
                            ("mcp_tools_list", self.list_tools),
                            ("mcp_disposable_root_and_fresh_session", self.status),
                            ("mcp_passive_retrieval_configuration", self.retrieval_status),
                            ("mcp_actual_qdrant_probe", self.qdrant_probe),
                            ("mcp_project_open_create", self.open_project),
                            ("mcp_memory_capture", self.capture),
                            ("mcp_exact_memory_recall", self.recall),
                            ("mcp_duplicate_keeps_caveat", self.duplicate),
                            ("mcp_memory_query", self.search),
                            ("mcp_session_and_project_isolation", self.session_isolation),
                            ("mcp_invalid_request_recovery", self.invalid_call),
                            ("mcp_concurrent_request_correlation", self.multiplex),
                        ]:
                            await self.run(name, lambda operation=operation: operation(session))
                        if self.args.expect_qdrant == "available":
                            await self.run("mcp_actual_qdrant_index", lambda: self.index_qdrant(session))
                            await self.run("mcp_memory_query_after_qdrant_index", lambda: self.search(session, True))
            finally:
                self.stderr_bytes += stderr.seek(0, os.SEEK_END)

    async def execute(self):
        (self.root / ".harness").mkdir()
        (self.root / ".harness/manifest.json").write_text(json.dumps({
            "harness_version": "synthetic-netmon-probe", "active_project_id": "__auto__",
        }), encoding="utf-8")
        await self.run("mcp_first_process_lifecycle", self.connection)
        if self.record_id:
            await self.run("mcp_second_process_lifecycle", lambda: self.connection(restart=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--qdrant-url", type=fixture_url)
    parser.add_argument("--expect-qdrant", choices=("available", "unavailable", "disabled"), default="disabled")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    if not 2 <= args.timeout <= 30:
        parser.error("timeout must be between two and thirty seconds")
    if bool(args.qdrant_url) != (args.expect_qdrant != "disabled"):
        parser.error("a fixture URL is required exactly when Qdrant is available or unavailable")
    with tempfile.TemporaryDirectory(prefix="awoki-mcp-netmon-") as temporary:
        probes = MCPProbes(args, Path(temporary))
        try:
            async def bounded_run():
                async with asyncio.timeout(90):
                    await probes.execute()
            asyncio.run(bounded_run())
        except Exception as exc:
            probes.checks.append({"name": "mcp_overall_execution", "status": "failed", "error": type(exc).__name__})
        versions = {}
        for distribution in ("mcp", "qdrant-client"):
            try:
                versions[distribution] = importlib.metadata.version(distribution)
            except importlib.metadata.PackageNotFoundError:
                versions[distribution] = "missing"
        report = {"phase": "actual-stdio-mcp", "checks": probes.checks,
                  "sdk_versions": versions, "tool_calls": probes.calls,
                  "tool_count": probes.tool_count, "protocol_versions": probes.protocol_versions,
                  "server_stderr_bytes": probes.stderr_bytes, "qdrant_expectation": args.expect_qdrant,
                  "qdrant_collection": probes.collection if args.qdrant_url else None,
                  "provider_calls_requested": False, "disposable_state": True,
                  "semantic_quality_evaluated": False}
        print(json.dumps(report, sort_keys=True), flush=True)
        return 1 if any(row["status"] == "failed" for row in probes.checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
