"""Real loopback socket checks for ProbeServer in a network-isolated container.

Run with --network none and no running gateway. Only the installed gateway module
is imported; no relay or credentials are used. Every wait has a finite deadline.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import socket
import sys
import time


GATEWAY_PATH = Path("/opt/awoki-netmon/gateway.py")
FRAME = bytes(range(16))


class ProbeFailure(Exception):
    """A static diagnostic code, never data from a config or response."""


def load_gateway():
    sys.path.insert(0, str(GATEWAY_PATH.parent))
    spec = importlib.util.spec_from_file_location("awoki_health_probe_gateway", GATEWAY_PATH)
    if spec is None or spec.loader is None:
        raise ProbeFailure("gateway_import_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def receive_exact(sock, count):
    result = bytearray()
    while len(result) < count:
        part = sock.recv(count - len(result))
        if not part:
            raise EOFError
        result.extend(part)
    return bytes(result)


def echo(sock):
    sock.sendall(FRAME)
    if receive_exact(sock, len(FRAME)) != FRAME:
        raise ProbeFailure("echo_mismatch")


def require_closed(sock):
    try:
        response = sock.recv(1)
    except ConnectionResetError:
        response = b""
    if response:
        raise ProbeFailure("unexpected_data_after_close")


class ServerProbes:
    def __init__(self, gateway):
        self.gateway = gateway
        self.checks = []
        self.connections = []

    def connect(self, test, timeout=1.0):
        sock = socket.create_connection(("127.0.0.1", self.gateway.ECHO_PORT), timeout=timeout)
        self.connections.append({
            "test": test, "source_ip": sock.getsockname()[0],
            "source_port": sock.getsockname()[1], "destination_ip": "127.0.0.1",
            "destination_port": self.gateway.ECHO_PORT, "protocol": "tcp", "family": "ipv4",
        })
        return sock

    def run(self, name, operation):
        started = time.monotonic()
        try:
            details = operation() or {}
            result = {"name": name, "status": "passed", "details": details}
        except ProbeFailure as exc:
            result = {"name": name, "status": "failed", "error": str(exc)}
        except Exception as exc:
            result = {"name": name, "status": "failed", "error": type(exc).__name__}
        result["family"] = "ipv4"
        result["duration_seconds"] = round(time.monotonic() - started, 3)
        self.checks.append(result)

    def concurrency(self):
        server = self.gateway.ProbeServer()
        clients = []
        try:
            for _ in range(8):
                conn = self.connect("health_server_eight_concurrent_clients")
                clients.append(conn)
                echo(conn)  # Establish acceptance before trying the next slot.
            started = time.monotonic()
            with self.connect("health_server_ninth_client_closed") as rejected:
                require_closed(rejected)
            reject_seconds = time.monotonic() - started
            if reject_seconds >= 1.0:
                raise ProbeFailure("ninth_client_not_promptly_closed")
            for conn in clients:
                echo(conn)  # A refused excess client must not disrupt accepted ones.
            clients.pop(0).close()
            deadline = time.monotonic() + 1.0
            while True:
                with server.lock:
                    remaining = len(server.connections)
                if remaining == 7:
                    break
                if time.monotonic() >= deadline:
                    raise ProbeFailure("closed_client_did_not_release_slot")
                time.sleep(0.01)
            replacement = self.connect("health_server_released_slot_reusable")
            clients.append(replacement)
            echo(replacement)
            for conn in clients:
                echo(conn)
            return {"accepted_clients": 8, "ninth_client_closed": True,
                    "rejection_seconds": round(reject_seconds, 3),
                    "accepted_clients_remain_usable": True, "released_slot_reused": True}
        finally:
            for conn in clients:
                conn.close()
            server.close()

    def idle_deadline(self):
        server = self.gateway.ProbeServer()
        try:
            with self.connect("health_server_idle_deadline", timeout=4.8) as conn:
                echo(conn)
                started = time.monotonic()
                require_closed(conn)
                elapsed = time.monotonic() - started
                if not 3.5 <= elapsed <= 4.8:
                    raise ProbeFailure("idle_deadline_outside_expected_window")
            return {"closed_after_idle_seconds": round(elapsed, 3)}
        finally:
            server.close()

    def lifetime_deadline(self):
        server = self.gateway.ProbeServer()
        try:
            started = time.monotonic()
            frames = 0
            with self.connect("health_server_total_lifetime", timeout=1.0) as conn:
                while True:
                    try:
                        echo(conn)
                    except (EOFError, ConnectionResetError, BrokenPipeError):
                        break
                    frames += 1
                    if time.monotonic() - started > 6.0:
                        raise ProbeFailure("connection_lifetime_not_bounded")
                    time.sleep(0.5)
                elapsed = time.monotonic() - started
                if not 4.5 <= elapsed <= 6.0 or frames < 8:
                    raise ProbeFailure("total_lifetime_outside_expected_window")
            return {"closed_after_seconds": round(elapsed, 3), "successful_frames": frames,
                    "keepalive_interval_seconds": 0.5, "idle_timeout_not_triggered": True}
        finally:
            server.close()

    def shutdown(self):
        server = self.gateway.ProbeServer()
        clients = []
        try:
            for _ in range(3):
                conn = self.connect("health_server_shutdown_client")
                clients.append(conn)
                echo(conn)
            started = time.monotonic()
            server.close()
            for conn in clients:
                require_closed(conn)
            if server.thread.is_alive():
                raise ProbeFailure("accept_thread_survived_shutdown")
            try:
                unexpected = self.connect("health_server_shutdown_listener", timeout=0.5)
            except ConnectionRefusedError:
                pass
            else:
                unexpected.close()
                raise ProbeFailure("listener_accepted_after_shutdown")
            elapsed = time.monotonic() - started
            if elapsed > 1.5:
                raise ProbeFailure("shutdown_not_prompt")
            return {"clients_closed": len(clients), "listener_closed": True,
                    "accept_thread_stopped": True, "shutdown_seconds": round(elapsed, 3)}
        finally:
            for conn in clients:
                conn.close()
            server.close()


def main():
    try:
        probes = ServerProbes(load_gateway())
    except Exception as exc:
        print(json.dumps({"phase": "health-server", "checks": [{
            "name": "health_server_import", "status": "failed", "error": type(exc).__name__}],
            "connections": []}, sort_keys=True), flush=True)
        return 1
    probes.run("health_server_concurrency_and_slot_reuse", probes.concurrency)
    probes.run("health_server_idle_deadline", probes.idle_deadline)
    probes.run("health_server_total_lifetime", probes.lifetime_deadline)
    probes.run("health_server_shutdown", probes.shutdown)
    print(json.dumps({"phase": "health-server", "checks": probes.checks,
                      "connections": probes.connections}, sort_keys=True), flush=True)
    return 1 if any(check["status"] == "failed" for check in probes.checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
