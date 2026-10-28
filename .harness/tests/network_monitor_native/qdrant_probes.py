"""Bounded real-Qdrant probes using only synthetic vectors and owned collections.

Run inside a disposable Awoki image attached to an isolated fixture network.
No provider, embedding, credential, live collection, or package download is used.
The seed/verify/cleanup phases support a driver-owned server restart. Reports
contain checks and socket metadata, never response bodies or arbitrary errors.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import importlib.metadata
import ipaddress
import json
import math
import re
import socket
import threading
import time
from pathlib import Path


SCHEMA = "awoki_network_monitor_synthetic_v1"
VECTOR = [1.0, 0.0, 0.0, 0.0]
MAX_BODY = 64 * 1024


class ProbeFailure(Exception):
    """Only static, credential-free diagnostic codes belong in this exception."""


def require(condition, code):
    if not condition:
        raise ProbeFailure(code)


def safe_host(value):
    if value == "qdrant":
        return value
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("host must be qdrant or a private fixture IP") from exc
    if not (address.is_private or address.is_loopback) or address.is_multicast or address.is_unspecified:
        raise argparse.ArgumentTypeError("host must be a private fixture IP")
    return str(address)


def safe_prefix(value):
    if not re.fullmatch(r"nm_[a-z0-9_]{4,40}", value):
        raise argparse.ArgumentTypeError("prefix must match nm_[a-z0-9_]{4,40}")
    return value


def proc_address(value, ipv6):
    raw, port = value.split(":")
    packed = bytes.fromhex(raw)
    packed = b"".join(packed[i:i + 4][::-1] for i in range(0, len(packed), 4))
    address = ipaddress.ip_address(socket.inet_ntop(socket.AF_INET6 if ipv6 else socket.AF_INET, packed))
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address), int(port, 16)


class QdrantProbes:
    def __init__(self, args):
        from qdrant_client import QdrantClient, models
        self.Client = QdrantClient
        self.models = models
        self.args = args
        self.checks = []
        self.connections = {}
        self.connection_lock = threading.Lock()
        self.owned = set()
        self.clients = []
        self.addresses = {str(ipaddress.ip_address(item[4][0])) for item in
                          socket.getaddrinfo(args.host, args.http_port, type=socket.SOCK_STREAM)}
        self.version = importlib.metadata.version("qdrant-client")

    def client(self, transport):
        return self.Client(host=self.args.host, port=self.args.http_port,
                           grpc_port=self.args.grpc_port, prefer_grpc=transport == "grpc",
                           timeout=self.args.timeout, check_compatibility=False,
                           grpc_options={"grpc.enable_http_proxy": 0}, trust_env=False)

    def capture_connections(self):
        # /proc/net is shared by the namespace, including old TIME_WAIT entries
        # and other clients. Bind each sampled tuple to a live socket FD owned
        # by this process; all callers sample before closing their SDK client.
        with self.connection_lock:
            inodes = set()
            for descriptor in Path("/proc/self/fd").iterdir():
                try:
                    target = descriptor.readlink().as_posix()
                except OSError:
                    # Concurrent workers may close descriptors while sampled.
                    continue
                match = re.fullmatch(r"socket:\[(\d+)\]", target)
                if match and match[1] != "0":
                    inodes.add(match[1])
            for filename, ipv6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
                path = Path(filename)
                if not path.exists():
                    continue
                for line in path.read_text().splitlines()[1:]:
                    fields = line.split()
                    if fields[3] != "01" or fields[9] not in inodes:
                        continue
                    source, source_port = proc_address(fields[1], ipv6)
                    target, target_port = proc_address(fields[2], ipv6)
                    if target not in self.addresses or target_port not in (self.args.http_port, self.args.grpc_port):
                        continue
                    key = (source, source_port, target, target_port)
                    self.connections[key] = {"test": "qdrant_process_connection",
                                             "source_ip": source, "source_port": source_port,
                                             "destination_ip": target, "destination_port": target_port,
                                             "protocol": "tcp", "family": "ipv6" if ipaddress.ip_address(target).version == 6 else "ipv4"}

    def run(self, name, operation):
        started = time.monotonic()
        try:
            details = operation() or {}
            check = {"name": name, "status": "passed", "details": details}
        except ProbeFailure as exc:
            check = {"name": name, "status": "failed", "error": str(exc)}
        except Exception as exc:
            check = {"name": name, "status": "failed", "error": type(exc).__name__}
        try:
            self.capture_connections()
        except Exception as exc:
            check = {"name": name, "status": "failed", "error": "connection_metadata_" + type(exc).__name__}
        check["duration_seconds"] = round(time.monotonic() - started, 3)
        self.checks.append(check)

    def name(self, suffix):
        require(suffix in ("rest", "grpc", "persist"), "collection_suffix_not_owned")
        return self.args.prefix + "_" + suffix

    def marker(self, label):
        return {"fixture_schema": SCHEMA, "owner": self.args.prefix,
                "label": label, "unicode": "Zażółć 🧪", "nested": {"synthetic": True}}

    def http(self, method, path, payload=None):
        conn = http.client.HTTPConnection(self.args.host, self.args.http_port, timeout=self.args.timeout)
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read(MAX_BODY + 1)
            require(len(body) <= MAX_BODY, "response_body_exceeded_bound")
            self.capture_connections()
            return response.status, body
        finally:
            conn.close()

    def health(self, path):
        status, body = self.http("GET", path)
        require(status == 200 and bool(body), "health_endpoint_not_ready")
        return {"http_status": status, "body_bytes": len(body)}

    def create(self, client, suffix):
        name = self.name(suffix)
        require(not client.collection_exists(name), "collection_already_exists_refusing_overwrite")
        require(client.create_collection(name, vectors_config=self.models.VectorParams(
            size=4, distance=self.models.Distance.COSINE)), "create_collection_not_confirmed")
        self.owned.add(name)
        points = [self.models.PointStruct(id=1, vector=VECTOR, payload=self.marker("one")),
                  self.models.PointStruct(id=2, vector=[0., 1., 0., 0.], payload=self.marker("two")),
                  self.models.PointStruct(id=3, vector=[0., 0., 1., 0.], payload=self.marker("three"))]
        result = client.upsert(name, points=points, wait=True)
        require(str(result.status).lower().endswith("completed"), "upsert_not_completed")
        require(client.count(name, exact=True).count == 3, "initial_count_mismatch")
        return {"points": 3, "vector_dimensions": 4, "wait_completed": True}

    def read(self, client, suffix, expected_count=3):
        name = self.name(suffix)
        rows = client.retrieve(name, ids=[1], with_payload=True, with_vectors=True)
        require(len(rows) == 1 and rows[0].id == 1, "sentinel_point_missing")
        require(rows[0].payload == self.marker("one"), "payload_changed")
        require(rows[0].vector == VECTOR, "vector_changed")
        require(client.count(name, exact=True).count == expected_count, "point_count_mismatch")
        result = client.query_points(name, query=VECTOR, limit=3, with_payload=True,
                                     query_filter=self.models.Filter(must=[self.models.FieldCondition(
                                         key="owner", match=self.models.MatchValue(value=self.args.prefix))]))
        require(result.points and result.points[0].id == 1, "nearest_neighbor_mismatch")
        require(math.isclose(result.points[0].score, 1., abs_tol=1e-6), "nearest_neighbor_score_mismatch")
        require(all(point.payload["owner"] == self.args.prefix for point in result.points), "query_filter_mismatch")
        return {"expected_count": expected_count, "unicode_and_nested_payload_preserved": True,
                "vector_preserved": True, "filtered_nearest_neighbor": 1}

    def mutate(self, client, suffix):
        name = self.name(suffix)
        require(name in self.owned, "mutation_collection_not_owned")
        client.set_payload(name, payload={"update_marker": "synthetic-update"}, points=[3], wait=True)
        rows = client.retrieve(name, ids=[3], with_payload=True)
        require(len(rows) == 1 and rows[0].payload.get("update_marker") == "synthetic-update", "payload_update_lost")
        client.delete(name, points_selector=self.models.PointIdsList(points=[2]), wait=True)
        require(client.retrieve(name, ids=[2]) == [], "deleted_point_still_visible")
        require(client.count(name, exact=True).count == 2, "delete_count_mismatch")
        return {"payload_update_preserved": True, "deleted_point_absent": True, "remaining_points": 2}

    def expected_server_error(self, client, suffix, transport, kind):
        import grpc
        from qdrant_client.http.exceptions import UnexpectedResponse
        name = self.name(suffix)
        if kind != "missing":
            require(name in self.owned, "invalid_write_collection_not_owned")
        try:
            if kind == "missing":
                client.get_collection(self.args.prefix + "_intentionally_missing")
            else:
                # A valid client model with the wrong vector dimensions must
                # reach the server, so a local Pydantic error cannot pass this.
                client.upsert(name, points=[self.models.PointStruct(id=99, vector=[1., 0., 0.],
                                                                   payload=self.marker("invalid"))], wait=True)
        except UnexpectedResponse as exc:
            require(transport == "rest", "grpc_request_fell_back_to_rest")
            allowed = {404} if kind == "missing" else {400, 422}
            require(exc.status_code in allowed, "unexpected_rest_error_status")
            return {"transport": transport, "http_status": exc.status_code, "server_error_preserved": True}
        except grpc.RpcError as exc:
            require(transport == "grpc", "rest_request_used_grpc")
            expected = grpc.StatusCode.NOT_FOUND if kind == "missing" else grpc.StatusCode.INVALID_ARGUMENT
            require(exc.code() == expected, "unexpected_grpc_error_status")
            return {"transport": transport, "grpc_status": exc.code().name, "server_error_preserved": True}
        raise ProbeFailure("expected_server_error_was_not_returned")

    def malformed_rest(self):
        require(self.name("rest") in self.owned, "malformed_query_collection_not_owned")
        status, _body = self.http("POST", "/collections/" + self.name("rest") + "/points/query", {"limit": -1})
        require(status in (400, 422), "malformed_rest_was_not_rejected")
        return {"http_status": status, "server_validation_preserved": True}

    def concurrent(self):
        require({self.name("rest"), self.name("grpc")} <= self.owned, "concurrent_collections_not_owned")
        def job(index):
            transport = "grpc" if index % 2 else "rest"
            client = self.client(transport)
            try:
                # Both transports concurrently mutate/read both collections.
                suffix = "grpc" if index % 3 else "rest"
                name = self.name(suffix)
                point_id = 100 + index
                client.upsert(name, points=[self.models.PointStruct(id=point_id, vector=VECTOR,
                                                                   payload=self.marker("concurrent"))], wait=True)
                row = client.retrieve(name, ids=[point_id], with_payload=True)
                require(len(row) == 1 and row[0].id == point_id and row[0].payload == self.marker("concurrent"),
                        "concurrent_write_read_mismatch")
                result = client.query_points(name, query=VECTOR, limit=1)
                require(bool(result.points), "concurrent_query_empty")
                return transport
            finally:
                self.capture_connections()
                client.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(job, range(12)))
        rest, grpc_client = self.client("rest"), self.client("grpc")
        try:
            require(rest.count(self.name("rest"), exact=True).count == 6, "concurrent_rest_count_mismatch")
            require(grpc_client.count(self.name("grpc"), exact=True).count == 10, "concurrent_grpc_count_mismatch")
        finally:
            self.capture_connections()
            rest.close()
            grpc_client.close()
        return {"workers": 4, "jobs": 12, "rest_jobs": results.count("rest"),
                "grpc_jobs": results.count("grpc"), "writes_reads_queries_verified": True}

    def cleanup(self, client, suffix, allow_missing=False):
        name = self.name(suffix)
        exists = client.collection_exists(name)
        if not exists:
            require(allow_missing, "cleanup_collection_missing")
            return {"already_absent": True}
        if name not in self.owned:
            sentinel = client.retrieve(name, ids=[1], with_payload=True)
            require(len(sentinel) == 1 and sentinel[0].payload == self.marker("one"),
                    "cleanup_ownership_marker_mismatch")
        require(client.delete_collection(name), "collection_delete_not_confirmed")
        require(not client.collection_exists(name), "deleted_collection_still_exists")
        self.owned.discard(name)
        return {"owned_collection_deleted": True}

    def execute(self):
        self.run("qdrant_healthz", lambda: self.health("/healthz"))
        self.run("qdrant_readyz", lambda: self.health("/readyz"))
        rest, grpc_client = self.client("rest"), self.client("grpc")
        self.clients.extend((rest, grpc_client))
        try:
            if self.args.phase == "exercise":
                for transport, client, other in (("rest", rest, grpc_client), ("grpc", grpc_client, rest)):
                    self.run("qdrant_" + transport + "_create_upsert", lambda client=client, transport=transport: self.create(client, transport))
                    self.run("qdrant_" + transport + "_retrieve_query", lambda client=client, transport=transport: self.read(client, transport))
                    self.run("qdrant_" + transport + "_cross_transport_read", lambda other=other, transport=transport: self.read(other, transport))
                    self.run("qdrant_" + transport + "_update_delete", lambda client=client, transport=transport: self.mutate(client, transport))
                    for kind in ("missing", "invalid_vector"):
                        self.run("qdrant_" + transport + "_" + kind,
                                 lambda client=client, transport=transport, kind=kind:
                                 self.expected_server_error(client, transport, transport, kind))
                    self.run("qdrant_" + transport + "_recovery_after_errors", lambda client=client, transport=transport: self.read(client, transport, 2))
                self.run("qdrant_rest_malformed_body", self.malformed_rest)
                self.run("qdrant_concurrent_rest_grpc", self.concurrent)
            elif self.args.phase == "seed":
                self.run("qdrant_persistence_seed", lambda: self.create(rest, "persist"))
                self.run("qdrant_persistence_seed_cross_transport", lambda: self.read(grpc_client, "persist"))
            elif self.args.phase == "verify":
                self.run("qdrant_persisted_rest_read", lambda: self.read(rest, "persist"))
                self.run("qdrant_persisted_grpc_read", lambda: self.read(grpc_client, "persist"))
            elif self.args.phase == "cleanup":
                self.run("qdrant_persistence_cleanup", lambda: self.cleanup(rest, "persist"))
        finally:
            # Do not touch a collection whose create failed or found a collision.
            if self.args.phase == "exercise":
                for suffix in ("rest", "grpc"):
                    if self.name(suffix) in self.owned:
                        self.run("qdrant_" + suffix + "_cleanup", lambda suffix=suffix: self.cleanup(rest, suffix))
            for client in self.clients:
                client.close()
        self.run("qdrant_both_transports_observed", self.require_transports)

    def require_transports(self):
        ports = {row["destination_port"] for row in self.connections.values()}
        required = {self.args.http_port, self.args.grpc_port}
        # Cleanup performs only REST; all other phases must use both protocols.
        if self.args.phase == "cleanup":
            required = {self.args.http_port}
        require(required <= ports, "required_transport_socket_not_observed")
        return {"ports": sorted(required), "socket_scope": "current_process"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=safe_host, default="qdrant")
    parser.add_argument("--http-port", type=int, default=6333)
    parser.add_argument("--grpc-port", type=int, default=6334)
    parser.add_argument("--prefix", type=safe_prefix, required=True)
    parser.add_argument("--phase", choices=("exercise", "seed", "verify", "cleanup"), default="exercise")
    parser.add_argument("--timeout", type=int, default=4)
    args = parser.parse_args()
    if args.http_port != 6333 or args.grpc_port != 6334:
        parser.error("this fixture intentionally targets only Qdrant ports 6333 and 6334")
    if not 1 <= args.timeout <= 10:
        parser.error("timeout must be 1 through 10 seconds")
    try:
        probes = QdrantProbes(args)
        probes.execute()
        report = {"phase": "qdrant-" + args.phase, "qdrant_client_version": probes.version,
                  "checks": probes.checks, "connections": list(probes.connections.values()),
                  "synthetic_vectors_only": True, "cleanup_pending": sorted(probes.owned)}
    except Exception as exc:
        report = {"phase": "qdrant-" + args.phase, "checks": [
            {"name": "qdrant_probe_execution", "status": "failed", "error": type(exc).__name__}],
            "connections": [], "synthetic_vectors_only": True}
    print(json.dumps(report, sort_keys=True), flush=True)
    return 1 if any(check["status"] != "passed" for check in report["checks"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
