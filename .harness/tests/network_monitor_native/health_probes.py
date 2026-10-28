"""Bounded local probes for a fixed-target forwarding-health connection.

All sockets connect to loopback. Fixture addresses appear only in synthetic
protocol payloads: their exact echo proves the health listener did not interpret
SOCKS or HTTP requests. The driver separately checks observed destination tuples.
No credentials, application payloads or arbitrary exception text enter reports.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import struct
import time


HEALTH_PORT = 15081
ECHO_PORT = 15082
FRAME_BYTES = 16
REQUESTED_FIXTURE_PORT = 65535


class ProbeFailure(Exception):
    """A static diagnostic code, never input or credential-bearing data."""


def receive_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        part = sock.recv(count - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    return bytes(data)


def frame_payload(payload):
    """Complete every echo frame so the fixture never waits on partial input."""
    return payload + b"x" * (-len(payload) % FRAME_BYTES)


class HealthProbes:
    def __init__(self, timeout=2.0):
        self.timeout = timeout
        self.checks = []
        self.connections = []

    def connect(self, test, port=HEALTH_PORT):
        sock = socket.create_connection(("127.0.0.1", port), timeout=self.timeout)
        self.connections.append({
            "test": test, "source_ip": sock.getsockname()[0],
            "source_port": sock.getsockname()[1], "destination_ip": "127.0.0.1",
            "destination_port": port, "protocol": "tcp", "family": "ipv4",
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

    def echo(self, name, payload, port=HEALTH_PORT, fragmented=False):
        wire = frame_payload(payload)
        if not FRAME_BYTES <= len(wire) <= 256:
            raise ProbeFailure("synthetic_payload_length_invalid")
        with self.connect(name, port) as sock:
            if fragmented:
                for byte in wire:
                    sock.sendall(bytes([byte]))
            else:
                sock.sendall(wire)
            # Real SOCKS/HTTP acceptance would return a protocol reply rather
            # than these exact input bytes, including all completed frames.
            response = receive_exact(sock, len(wire))
            if response != wire:
                raise ProbeFailure("fixed_target_echo_mismatch")
        return {"sent_bytes": len(wire), "verified_echo_bytes": len(wire),
                "fixed_echo_observed": True}

    def persistent(self, port):
        name = "health_persistent_relay_frames" if port == HEALTH_PORT else "health_persistent_direct_frames"
        with self.connect(name, port) as sock:
            for sequence in range(3):
                challenge = bytes([sequence]) * (FRAME_BYTES * (sequence + 1))
                sock.sendall(challenge)
                if receive_exact(sock, len(challenge)) != challenge:
                    raise ProbeFailure("persistent_frame_echo_mismatch")
        return {"requests": 3, "frames": 6, "single_connection": True}

    def bounded_frames(self, port):
        name = "health_relay_frame_limit" if port == HEALTH_PORT else "health_direct_frame_limit"
        challenge = bytes(range(256)) * 4
        with self.connect(name, port) as sock:
            sock.sendall(challenge)
            if receive_exact(sock, len(challenge)) != challenge:
                raise ProbeFailure("frame_limit_echo_mismatch")
            try:
                extra = sock.recv(1)
            except ConnectionResetError:
                extra = b""
            if extra:
                raise ProbeFailure("echo_exceeded_frame_limit")
        return {"frames": 64, "echoed_bytes": len(challenge), "closed_at_frame_limit": True}

    def partial_frame(self):
        started = time.monotonic()
        with self.connect("health_partial_frame_deadline") as sock:
            sock.sendall(b"x")
            try:
                response = sock.recv(1)
            except ConnectionResetError:
                response = b""
            if response:
                raise ProbeFailure("partial_frame_unexpectedly_echoed")
        return {"partial_frame_closed": True, "close_seconds": round(time.monotonic() - started, 3)}

    def protocol_request(self, name, target, protocol):
        address = ipaddress.ip_address(target)
        if protocol == "socks5":
            atyp = b"\x01" if address.version == 4 else b"\x04"
            payload = b"\x05\x01\x00\x05\x01\x00" + atyp + address.packed + struct.pack("!H", REQUESTED_FIXTURE_PORT)
        elif protocol == "socks4":
            payload = b"\x04\x01" + struct.pack("!H", REQUESTED_FIXTURE_PORT) + address.packed + b"\x00"
        elif protocol == "socks4a":
            payload = b"\x04\x01" + struct.pack("!H", REQUESTED_FIXTURE_PORT) + b"\x00\x00\x00\x01\x00" + target.encode("ascii") + b"\x00"
        elif protocol == "http_connect":
            authority = f"[{target}]:{REQUESTED_FIXTURE_PORT}" if address.version == 6 else f"{target}:{REQUESTED_FIXTURE_PORT}"
            payload = f"CONNECT {authority} HTTP/1.1\r\n\r\n".encode("ascii")
        elif protocol == "http_absolute_uri":
            authority = f"[{target}]:{REQUESTED_FIXTURE_PORT}" if address.version == 6 else f"{target}:{REQUESTED_FIXTURE_PORT}"
            payload = f"GET http://{authority}/ok HTTP/1.0\r\n\r\n".encode("ascii")
        else:
            raise ProbeFailure("unknown_test_protocol")
        details = self.echo(name, payload)
        details["requested_target_ip"] = target
        details["requested_target_port"] = REQUESTED_FIXTURE_PORT
        details["target_address_used_only_as_payload"] = True
        return details

    def baseline(self, backends):
        cases = [
            ("health_fixed_relay_echo", b"awoki-probe-test!", HEALTH_PORT, False),
            ("health_direct_echo", b"awoki-probe-test!", ECHO_PORT, False),
            ("health_fragmented_echo", b"awoki-probe-test!", HEALTH_PORT, True),
            ("health_malformed_request_echoed", bytes(range(FRAME_BYTES)), HEALTH_PORT, False),
            ("health_udp_associate_request_echoed",
             b"\x05\x01\x00\x05\x03\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", ECHO_PORT),
             HEALTH_PORT, False),
        ]
        for name, payload, port, fragmented in cases:
            self.run(name, lambda name=name, payload=payload, port=port, fragmented=fragmented:
                     self.echo(name, payload, port, fragmented))
        for port in (HEALTH_PORT, ECHO_PORT):
            kind = "relay" if port == HEALTH_PORT else "direct"
            self.run(f"health_persistent_{kind}_frames", lambda port=port: self.persistent(port))
            self.run(f"health_{kind}_frame_limit", lambda port=port: self.bounded_frames(port))
        self.run("health_partial_frame_deadline", self.partial_frame)
        for target in backends:
            family = "ipv6" if ipaddress.ip_address(target).version == 6 else "ipv4"
            protocols = ["socks5", "http_connect", "http_absolute_uri"]
            if family == "ipv4":
                protocols.extend(["socks4", "socks4a"])
            for protocol in protocols:
                name = f"health_{protocol}_{family}_request_echoed"
                self.run(name, lambda name=name, target=target, protocol=protocol:
                         self.protocol_request(name, target, protocol))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", required=True, type=lambda value: str(ipaddress.ip_address(value)))
    parser.add_argument("--backend-v6", type=lambda value: str(ipaddress.IPv6Address(value)))
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    if not 0 < args.timeout <= 5:
        parser.error("timeout must be greater than zero and at most five seconds")
    probes = HealthProbes(args.timeout)
    probes.baseline([args.backend] + ([args.backend_v6] if args.backend_v6 else []))
    report = {"phase": "health-fixed-target", "checks": probes.checks, "connections": probes.connections}
    print(json.dumps(report, sort_keys=True), flush=True)
    return 1 if any(check["status"] == "failed" for check in probes.checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
