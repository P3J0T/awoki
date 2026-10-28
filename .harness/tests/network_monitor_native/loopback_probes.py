"""Exercise local TCP and UDP without external destinations or raw sockets."""
from __future__ import annotations

import argparse
import json
import socket
import threading


def probe(ip, port, transport):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    kind = socket.SOCK_STREAM if transport == "tcp" else socket.SOCK_DGRAM
    errors = []
    payload = b"awoki-local-monitor-fixture\x00\xff"
    with socket.socket(family, kind) as listener:
        listener.settimeout(6)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((ip, port))
        if transport == "tcp":
            listener.listen(1)

        def server():
            try:
                if transport == "tcp":
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(5)
                        data = bytearray()
                        while len(data) < len(payload):
                            part = conn.recv(len(payload) - len(data))
                            if not part:
                                break
                            data.extend(part)
                        conn.sendall(data)
                else:
                    data, source = listener.recvfrom(4096)
                    listener.sendto(data, source)
            except Exception as exc:
                errors.append(type(exc).__name__)

        worker = threading.Thread(target=server, daemon=True)
        worker.start()
        with socket.socket(family, kind) as client:
            client.settimeout(6)
            client.connect((ip, port))
            connection = {"test": f"loopback_{transport}_{port}", "source_port": client.getsockname()[1],
                          "destination_ip": ip, "destination_port": port, "protocol": transport,
                          "family": "ipv6" if family == socket.AF_INET6 else "ipv4"}
            client.sendall(payload)
            received = bytearray()
            while len(received) < len(payload):
                part = client.recv(4096)
                if not part:
                    break
                received.extend(part)
            assert received == payload, "local payload changed"
        worker.join(7)
        assert not worker.is_alive() and not errors, errors
    return connection


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ipv6", action="store_true")
    args = parser.parse_args()
    checks, connections = [], []
    for ip in ["127.0.0.1"] + (["::1"] if args.ipv6 else []):
        for transport, port in [("tcp", 80), ("tcp", 443), ("tcp", 8088), ("udp", 15081), ("udp", 15082)]:
            name = f"{'ipv6' if ':' in ip else 'ipv4'}.loopback_{transport}_{port}"
            try:
                connections.append(probe(ip, port, transport))
                checks.append({"name": name, "status": "passed"})
            except Exception as exc:
                checks.append({"name": name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    print(json.dumps({"phase": "loopback", "checks": checks, "connections": connections}))
    return int(any(check["status"] == "failed" for check in checks))


if __name__ == "__main__":
    raise SystemExit(main())
