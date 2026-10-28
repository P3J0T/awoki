"""Credential-free, isolated network fixtures for the production monitor gateway."""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import socket
import socketserver
import ssl
import struct
import threading
import time
from urllib.parse import urlsplit

LARGE = b"awoki-synthetic-payload\n" * 100000
OBSERVATIONS: list[dict] = []
LOCK = threading.Lock()


def observe(value: dict) -> None:
    with LOCK:
        OBSERVATIONS.append(value)
        del OBSERVATIONS[:-256]


class HTTPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        self.request.settimeout(8)
        context = getattr(self.server, "tls_context", None)
        if context is not None:
            header = self.request.recv(5, socket.MSG_PEEK)
            if len(header) == 5:
                length = 5 + int.from_bytes(header[3:5], "big")
                deadline = time.monotonic() + 3
                wire = b""
                while len(wire) < length and time.monotonic() < deadline:
                    wire = self.request.recv(length, socket.MSG_PEEK)
                    if len(wire) < length:
                        time.sleep(0.005)
                observe({"type": "tls_first_record", "sha256": hashlib.sha256(wire).hexdigest(),
                         "length": len(wire)})
            self.request = context.wrap_socket(self.request, server_side=True)
        super().setup()

    def log_message(self, *_args) -> None:
        pass  # Never log fixture request contents, including synthetic canaries.

    def handle_one_request(self) -> None:
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if self.raw_requestline.startswith(b"AWOKI-RAW:"):
                self.wfile.write(self.raw_requestline)
                self.wfile.flush()
                self.close_connection = True
                return
            if self.raw_requestline == b"AWOKI-HALF-CLOSE:\n":
                # Wait for client EOF before responding, to prove the relay
                # preserves a half-close without losing the return direction.
                payload = self.rfile.read(65537)
                if len(payload) <= 65536:
                    self.wfile.write(payload)
                    self.wfile.flush()
                self.close_connection = True
                return
            if len(self.raw_requestline) > 65536:
                self.requestline = self.request_version = self.command = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            method = getattr(self, "do_" + self.command, None)
            if method is None:
                self.send_error(501)
                return
            method()
            self.wfile.flush()
        except (TimeoutError, ConnectionError, ssl.SSLError):
            self.close_connection = True

    def send_body(self, body: bytes, status: int = 200, **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/redirect":
            self.send_body(b"", 302, Location="/ok")
        elif path in ("/stream", "/long-stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for index in range(100 if path == "/long-stream" else 4):
                part = f"data: {index}\n\n".encode()
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                self.wfile.flush()
                time.sleep(0.2)
            self.wfile.write(b"0\r\n\r\n")
        elif path == "/delay":
            time.sleep(0.5)
            self.send_body(b"delayed\n")
        elif path == "/large":
            self.send_body(LARGE)
        elif path == "/observations":
            with LOCK:
                body = json.dumps(OBSERVATIONS).encode()
            self.send_body(body)
        else:
            self.send_body(b"awoki-fixture-ok\n")

    def do_POST(self) -> None:
        remaining = int(self.headers.get("Content-Length", "0"))
        digest = hashlib.sha256()
        length = remaining
        while remaining:
            part = self.rfile.read(min(65536, remaining))
            if not part:
                self.close_connection = True
                return
            digest.update(part)
            remaining -= len(part)
        self.send_body(json.dumps({"bytes": length, "sha256": digest.hexdigest()}).encode())


class HTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # These synthetic listeners need no reverse DNS, including for ::.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "fixture.test"
        self.server_port = self.server_address[1]

    def handle_error(self, *_args) -> None:
        pass  # Intentional malformed/TLS-aborted probes are expected.


class Echo(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(5)
        while True:
            data = self.request.recv(65536)
            if not data:
                return
            self.request.sendall(data)


class UDPEcho(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data, sock = self.request
        sock.sendto(data, self.client_address)


class DNS(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        query, sock = self.request
        answer = dns_answer(query)
        if answer is not None:
            sock.sendto(answer, self.client_address)


def dns_answer(query):
    if len(query) < 17:
        return None
    # A fixed synthetic answer; the fixture never forwards DNS externally.
    answer = query[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + query[12:]
    return answer + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x00\x00\x04\x7f\x00\x00\x01"


class TCPDNS(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(5)
        header = self.rfile.read(2)
        if len(header) != 2:
            return
        length = struct.unpack("!H", header)[0]
        if not 17 <= length <= 4096:
            return
        query = self.rfile.read(length)
        if len(query) != length:
            return
        answer = dns_answer(query)
        self.wfile.write(struct.pack("!H", len(answer)) + answer)


class TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class IPv6Only:
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class HTTPServer6(IPv6Only, HTTPServer):
    pass


class TCPServer6(IPv6Only, TCPServer):
    pass


class UDPServer6(IPv6Only, socketserver.ThreadingUDPServer):
    pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--ipv6", action="store_true")
    args = parser.parse_args()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(args.cert, args.key)
    servers = []
    families = [("0.0.0.0", HTTPServer, TCPServer, socketserver.ThreadingUDPServer)]
    if args.ipv6:
        families.append(("::", HTTPServer6, TCPServer6, UDPServer6))
    for address, http_server, tcp_server, udp_server in families:
        for port in (80, 443, 8080, 8443):
            server = http_server((address, port), HTTPHandler)
            if port in (443, 8443):
                server.tls_context = tls
            servers.append(server)
        for port in (22, 5432, 6379, 9000, 65535):
            servers.append(tcp_server((address, port), Echo))
        servers.append(tcp_server((address, 53), TCPDNS))
        for port in (80, 123, 443, 9001, 65535):
            servers.append(udp_server((address, port), UDPEcho))
        servers.append(udp_server((address, 53), DNS))
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    print(json.dumps({"status": "ready", "tcp_ports": [22, 53, 80, 443, 5432, 6379, 8080, 8443, 9000, 65535],
                      "udp_ports": [53, 80, 123, 443, 9001, 65535], "ipv6": args.ipv6}), flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
