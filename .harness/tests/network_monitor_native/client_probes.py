"""Native bounded probes: all destinations are one supplied internal fixture IP."""
from __future__ import annotations

import argparse
import concurrent.futures
import errno
import hashlib
import http.client
import ipaddress
import json
import socket
import ssl
import struct
import sys
import threading
import time

CANARY = "AWOKI_SYNTHETIC_PRIVATE_CANARY_92c281cc"
LARGE = b"awoki-synthetic-payload\n" * 100000
DNS_QUERY = (b"\x32\x81\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
             b"\x07fixture\x04test\x00\x00\x01\x00\x01")


class ProbeUnavailable(Exception):
    """A measured platform permission limit, never a traffic failure."""


def internet_checksum(data):
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return (~total) & 0xffff


def receive_exact(sock, count):
    """Read a bounded frame, detecting both fragmentation and early EOF."""
    received = bytearray()
    while len(received) < count:
        part = sock.recv(count - len(received))
        if not part:
            raise EOFError(f"incomplete fixture frame: {len(received)}/{count}")
        received.extend(part)
    return bytes(received)


def validate_dns_response(response):
    expected = (DNS_QUERY[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + DNS_QUERY[12:]
                + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x00\x00\x04\x7f\x00\x00\x01")
    assert response == expected, "unexpected synthetic DNS answer"


class Probes:
    def __init__(self, ip: str, cert: str):
        self.family = "ipv6" if ipaddress.ip_address(ip).version == 6 else "ipv4"
        self.socket_family = socket.AF_INET6 if self.family == "ipv6" else socket.AF_INET
        self.ip = ip
        self.cert = cert
        self.checks: list[dict] = []
        self.connections: list[dict] = []
        self.lock = threading.Lock()

    def record_connection(self, sock, port, test, protocol="tcp"):
        with self.lock:
            self.connections.append({"test": test, "source_port": sock.getsockname()[1],
                                     "destination_ip": self.ip, "destination_port": port,
                                     "protocol": protocol, "family": self.family})

    def connect(self, port=80, test="http", tls=False, sni=True):
        sock = socket.create_connection((self.ip, port), timeout=6)
        self.record_connection(sock, port, test)
        if tls:
            context = ssl.create_default_context(cafile=self.cert)
            if not sni:
                context.check_hostname = False
            sock = context.wrap_socket(sock, server_hostname="fixture.test" if sni else None)
        conn = http.client.HTTPConnection(self.ip, port, timeout=6)
        conn.sock = sock
        return conn

    def http(self, port=80, path="/ok", test="http", tls=False, sni=True, headers=None):
        conn = self.connect(port, test, tls, sni)
        try:
            conn.request("GET", path, headers=headers or {"Host": "fixture.test"})
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    def run(self, name, operation):
        started = time.monotonic()
        try:
            details = operation() or {}
            result = {"name": name, "status": "passed", "details": details}
        except ProbeUnavailable as exc:
            result = {"name": name, "status": "skipped", "details": {"reason": str(exc)}}
        except Exception as exc:
            result = {"name": name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        result["duration_seconds"] = round(time.monotonic() - started, 3)
        self.checks.append(result)

    def expect_http(self, **kwargs):
        status, _headers, body = self.http(**kwargs)
        assert status == 200 and body == b"awoki-fixture-ok\n", (status, len(body))
        return {"status": status, "body_bytes": len(body)}

    def redirect(self):
        status, headers, body = self.http(path="/redirect", test="http_redirect")
        assert status == 302 and headers.get("Location") == "/ok"
        self.expect_http(path=headers["Location"], test="http_redirect_follow")
        return {"redirect_status": status, "follow_status": 200}

    def stream(self):
        conn = self.connect(test="http_chunked_sse")
        started = time.monotonic()
        try:
            conn.request("GET", "/stream", headers={"Host": "stream.fixture.test"})
            response = conn.getresponse()
            assert response.status == 200 and response.chunked
            times, received = [], []
            while True:
                line = response.readline()
                if not line:
                    break
                if line.startswith(b"data:"):
                    times.append(time.monotonic() - started)
                    received.append(line)
            assert received == [f"data: {i}\n".encode() for i in range(4)]
            assert times[0] < 2 and times[-1] - times[0] >= 0.3, times
            return {"event_arrival_seconds": [round(t, 3) for t in times]}
        finally:
            conn.close()

    def delayed(self):
        started = time.monotonic()
        status, _, body = self.http(path="/delay", test="http_delayed")
        elapsed = time.monotonic() - started
        assert status == 200 and body == b"delayed\n" and 0.4 <= elapsed < 5
        return {"response_seconds": round(elapsed, 3)}

    def interrupted_stream(self):
        conn = self.connect(test="existing_stream_interruption")
        events = 0
        observed_error = None
        try:
            conn.request("GET", "/long-stream", headers={"Host": "fixture.test"})
            response = conn.getresponse()
            assert response.status == 200 and response.chunked
            line = bytearray()
            while True:
                try:
                    # HTTPResponse.readline() delegates to BufferedIOBase,
                    # whose peek path may turn a missing terminal chunk into
                    # plain EOF. read(1) uses the strict chunk parser directly.
                    byte = response.read(1)
                except (http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
                    observed_error = type(exc).__name__
                    break
                if not byte:
                    break
                line.extend(byte)
                assert len(line) <= 4096, "unexpected oversized fixture event"
                if byte == b"\n":
                    if line.startswith(b"data:"):
                        events += 1
                        if events == 1:
                            print("existing-stream-ready", file=sys.stderr, flush=True)
                    line.clear()
            assert 1 <= events < 100, events
            assert observed_error is not None, "stream closed without exposing truncated chunked response"
            return {"events_before_interruption": events, "stream_error": observed_error,
                    "connections_attempted": 1, "automatic_replay": False}
        finally:
            conn.close()

    def keepalive(self):
        conn = self.connect(test="http_keepalive")
        port = conn.sock.getsockname()[1]
        try:
            for _ in range(5):
                conn.request("GET", "/ok", headers={"Host": "keepalive.fixture.test"})
                response = conn.getresponse()
                assert response.status == 200 and response.read() == b"awoki-fixture-ok\n"
                assert conn.sock is not None and conn.sock.getsockname()[1] == port
            return {"requests": 5, "single_connection": True}
        finally:
            conn.close()

    def concurrent(self, count=12):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.expect_http(test="http_concurrent"), range(count)))
        return {"requests": len(results), "max_workers": 4}

    def large(self):
        status, _, body = self.http(path="/large", test="http_large_download")
        assert status == 200 and hashlib.sha256(body).digest() == hashlib.sha256(LARGE).digest()
        conn = self.connect(443, "tls_large_upload", tls=True)
        try:
            conn.request("POST", "/upload", body=LARGE, headers={"Host": "fixture.test"})
            response = conn.getresponse()
            report = json.loads(response.read())
            assert response.status == 200 and report == {"bytes": len(LARGE), "sha256": hashlib.sha256(LARGE).hexdigest()}
            return {"download_bytes": len(body), "upload_bytes": len(LARGE), "sha256": report["sha256"]}
        finally:
            conn.close()

    def raw(self):
        payload = b"AWOKI-RAW:synthetic-non-http-wire-data\n"
        with socket.create_connection((self.ip, 80), timeout=6) as sock:
            self.record_connection(sock, 80, "raw_tcp80_unknown")
            sock.sendall(payload)
            received = sock.recv(1024)
            assert received == payload, len(received)
        return {"unchanged_bytes": len(payload)}

    def malformed(self):
        with socket.create_connection((self.ip, 80), timeout=6) as sock:
            self.record_connection(sock, 80, "malformed_http80_unknown")
            sock.sendall(b"INVALID HTTP WIRE\r\n\r\n")
            body = sock.recv(2048)
            assert b"400" in body, len(body)
        return {"backend_rejected": True}

    def tcp_echo(self, port=9000):
        payload = bytes(range(256)) * 256
        test = "direct_tcp_echo" if port == 9000 else f"direct_opaque_tcp{port}"
        with socket.create_connection((self.ip, port), timeout=6) as sock:
            self.record_connection(sock, port, test)
            sock.sendall(payload)
            assert receive_exact(sock, len(payload)) == payload
        return {"unchanged_bytes": len(payload), "scope": "opaque TCP echo; no application protocol claim"}

    def fragmented_http(self, port):
        request = b"GET /ok HTTP/1.1\r\nHost: fixture.test\r\nConnection: close\r\n\r\n"
        with socket.create_connection((self.ip, port), timeout=6) as sock:
            self.record_connection(sock, port, f"fragmented_http{port}")
            # Separate bounded writes exercise partial headers; TCP packet
            # boundaries are deliberately not assumed by either endpoint.
            for index in range(0, len(request), 3):
                sock.sendall(request[index:index + 3])
                time.sleep(0.002)
            response = http.client.HTTPResponse(sock)
            response.begin()
            assert response.status == 200 and response.read() == b"awoki-fixture-ok\n"
            response.close()
        return {"request_bytes": len(request), "write_fragment_bytes": 3}

    def half_close(self, port):
        payload = bytes(range(256)) * 256
        with socket.create_connection((self.ip, port), timeout=6) as sock:
            self.record_connection(sock, port, f"tcp{port}_half_close")
            if port == 80:
                sock.sendall(b"AWOKI-HALF-CLOSE:\n")
            for index in range(0, len(payload), 257):
                sock.sendall(payload[index:index + 257])
            sock.shutdown(socket.SHUT_WR)
            assert receive_exact(sock, len(payload)) == payload
            assert sock.recv(1) == b"", "fixture did not close its response side"
        return {"unchanged_bytes": len(payload), "write_fragment_bytes": 257,
                "write_half_closed": True, "response_after_half_close": True}

    def tcp_dns(self):
        wire = struct.pack("!H", len(DNS_QUERY)) + DNS_QUERY
        with socket.create_connection((self.ip, 53), timeout=6) as sock:
            self.record_connection(sock, 53, "direct_dns_tcp53")
            # DNS-over-TCP framing can itself arrive split across reads.
            for index in range(0, len(wire), 3):
                sock.sendall(wire[index:index + 3])
            length = struct.unpack("!H", receive_exact(sock, 2))[0]
            assert 12 <= length <= 4096, length
            response = receive_exact(sock, length)
            validate_dns_response(response)
        return {"request_bytes": len(wire), "response_bytes": len(response) + 2,
                "protocol": "synthetic DNS over TCP"}

    def udp(self, dns=False, port=None):
        port = 53 if dns else port or 9001
        payload = DNS_QUERY if dns else b"synthetic-udp-echo\x00\xff"
        with socket.socket(self.socket_family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(4)
            sock.connect((self.ip, port))
            self.record_connection(sock, port, "direct_dns" if dns else
                                   "direct_udp_echo" if port == 9001 else f"direct_udp{port}", "udp")
            sock.send(payload)
            response = sock.recv(4096)
            if dns:
                validate_dns_response(response)
            else:
                assert response == payload
                # Empty and MTU-sized datagrams must retain their boundaries.
                for extra in (b"", bytes(range(256)) * 4 + b"boundary"):
                    sock.send(extra)
                    assert sock.recv(4096) == extra
        return {"request_bytes": len(payload), "response_bytes": len(response),
                "scope": "synthetic DNS over UDP" if dns else "UDP echo; no QUIC/NTP protocol claim",
                "datagrams": 1 if dns else 3}

    def refused(self):
        sock = socket.socket(self.socket_family, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.bind(("::" if self.family == "ipv6" else "0.0.0.0", 0))
        self.record_connection(sock, 8099, "controlled_refusal_unknown")
        try:
            result = sock.connect_ex((self.ip, 8099))
            assert result != 0
            return {"connect_errno": result}
        finally:
            sock.close()

    def icmp(self):
        ipv6 = self.family == "ipv6"
        protocol = socket.IPPROTO_ICMPV6 if ipv6 else socket.IPPROTO_ICMP
        try:
            sock = socket.socket(self.socket_family, socket.SOCK_DGRAM, protocol)
        except OSError as exc:
            if exc.errno in {errno.EPERM, errno.EACCES}:
                raise ProbeUnavailable("kernel denied unprivileged ICMP datagram socket") from exc
            raise
        with sock:
            sock.settimeout(4)
            sock.connect((self.ip, 0))
            payload = b"awoki-synthetic-icmp-monitor-check"
            request_type, reply_type = (128, 129) if ipv6 else (8, 0)
            wire = struct.pack("!BBHHH", request_type, 0, 0, 0, 1) + payload
            # Linux fills the ICMPv6 pseudo-header checksum and allocates the
            # echo identifier for these unprivileged datagram sockets.
            if not ipv6:
                wire = wire[:2] + struct.pack("!H", internet_checksum(wire)) + wire[4:]
            echo_id = sock.getsockname()[1]
            with self.lock:
                self.connections.append({"test": "direct_icmp_echo", "source_port": None,
                                         "destination_ip": self.ip, "destination_port": None,
                                         "protocol": "icmpv6" if ipv6 else "icmp", "family": self.family,
                                         "echo_id": echo_id})
            sock.send(wire)
            reply = sock.recv(4096)
            assert len(reply) == len(wire) and reply[8:] == payload, len(reply)
            received_type, code, _checksum, identifier, sequence = struct.unpack("!BBHHH", reply[:8])
            assert (received_type, code, identifier, sequence) == (reply_type, 0, echo_id, 1)
        return {"request_bytes": len(wire), "response_bytes": len(reply), "echo_id": echo_id,
                "scope": "unprivileged ICMP echo; no raw-socket capability"}

    def ech(self):
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        context = ssl.create_default_context(cafile=self.cert)
        tls = context.wrap_bio(incoming, outgoing, server_side=False, server_hostname="outer.fixture.test")
        try:
            tls.do_handshake()
        except ssl.SSLWantReadError:
            pass
        original = outgoing.read()
        assert original[0] == 22 and original[5] == 1
        hello = bytearray(original[9:])
        pos = 34
        pos += 1 + hello[pos]
        pos += 2 + int.from_bytes(hello[pos:pos + 2], "big")
        pos += 1 + hello[pos]
        ext_length = int.from_bytes(hello[pos:pos + 2], "big")
        assert pos + 2 + ext_length == len(hello)
        # A syntactically framed opaque ECH extension, NOT a real ECH session.
        extension = b"\xfe\x0d\x00\x10" + b"\x00" * 16
        hello[pos:pos + 2] = (ext_length + len(extension)).to_bytes(2, "big")
        hello.extend(extension)
        handshake = b"\x01" + len(hello).to_bytes(3, "big") + hello
        wire = original[:3] + len(handshake).to_bytes(2, "big") + handshake
        digest = hashlib.sha256(wire).hexdigest()
        with socket.create_connection((self.ip, 443), timeout=6) as sock:
            self.record_connection(sock, 443, "ech_clienthello_wire_passthrough")
            sock.sendall(wire)
            sock.recv(8192)
        _, _, body = self.http(port=8080, path="/observations", test="fixture_observations")
        assert any(row.get("sha256") == digest for row in json.loads(body)), digest
        return {"wire_sha256": digest, "wire_bytes": len(wire),
                "scope": "Synthetic ECH-extension ClientHello reached backend unchanged; real ECH encryption is not exercised"}

    def baseline(self):
        self.run("http80", lambda: self.expect_http(test="http80"))
        self.run("tls443_verified_certificate", lambda: self.expect_http(port=443, tls=True, test="tls443_sni"))
        self.run("http_redirect", self.redirect)
        self.run("chunked_sse_incremental_delivery", self.stream)
        self.run("delayed_response", self.delayed)
        self.run("keepalive", self.keepalive)
        self.run("concurrency", self.concurrent)
        self.run("large_bidirectional_payload", self.large)
        self.run("sensitive_canaries_sent", lambda: self.expect_http(
            path="/ok?api_key=" + CANARY, test="sensitive_canaries",
            headers={"Host": "privacy.fixture.test", "Authorization": "Bearer " + CANARY,
                     "Cookie": "session=" + CANARY, "X-API-Key": CANARY}))
        self.run("direct_http8080", lambda: self.expect_http(port=8080, test="direct_http8080"))
        self.run("direct_tls8443_verified_certificate", lambda: self.expect_http(
            port=8443, tls=True, test="direct_tls8443_sni"))
        self.run("direct_tcp_echo", self.tcp_echo)
        for port in (22, 5432, 6379, 65535):
            self.run(f"direct_opaque_tcp{port}", lambda port=port: self.tcp_echo(port=port))
        self.run("direct_udp_echo", self.udp)
        for port in (80, 123, 443, 65535):
            self.run(f"direct_udp{port}", lambda port=port: self.udp(port=port))
        self.run("direct_dns", lambda: self.udp(dns=True))
        self.run("direct_dns_tcp53", self.tcp_dns)
        self.run("direct_icmp_echo", self.icmp)
        for port in (80, 8080):
            self.run(f"fragmented_http{port}", lambda port=port: self.fragmented_http(port))
        for port in (80, 9000):
            self.run(f"tcp{port}_half_close", lambda port=port: self.half_close(port))
        self.run("raw_tcp80_passthrough", self.raw)
        self.run("malformed_http80_passthrough", self.malformed)
        self.run("tls_without_sni", lambda: self.expect_http(port=443, tls=True, sni=False,
                                                           test="tls443_no_sni_unknown"))
        self.run("ech_clienthello_wire_passthrough", self.ech)
        self.run("controlled_connection_refusal", self.refused)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", required=True)
    parser.add_argument("--backend-v6")
    parser.add_argument("--cert", required=True)
    parser.add_argument("--phase", choices=["baseline", "fallback", "recovered", "logstress",
                        "hung-fallback", "hung-recovered", "existing-stream", "gateway-death", "degraded",
                        "collector-stopped", "collector-recovered"], default="baseline")
    parser.add_argument("--start-delay", type=float, default=0)
    args = parser.parse_args()
    if args.start_delay:
        print("delayed-client-ready", file=sys.stderr, flush=True)
        time.sleep(args.start_delay)
    checks, connections = [], []
    addresses = [args.backend]
    if args.backend_v6 and args.phase != "existing-stream":
        addresses.append(args.backend_v6)
    for address in addresses:
        probes = Probes(address, args.cert)
        if args.phase == "baseline":
            probes.baseline()
        elif args.phase == "logstress":
            probes.run("bounded_log_traffic", lambda: probes.concurrent(count=400))
        elif args.phase == "existing-stream":
            probes.run("existing_stream_reports_error_without_replay", probes.interrupted_stream)
        else:
            probes.run(args.phase + "_http80", lambda: probes.expect_http(test=args.phase + "_http80"))
            probes.run(args.phase + "_tls443", lambda: probes.expect_http(port=443, tls=True, test=args.phase + "_tls443"))
            probes.run(args.phase + "_direct_tcp", probes.tcp_echo)
            probes.run(args.phase + "_direct_udp", probes.udp)
            probes.run(args.phase + "_direct_udp443", lambda: probes.udp(port=443))
        for check in probes.checks:
            check["family"] = probes.family
            if probes.family == "ipv6":
                check["name"] = "ipv6." + check["name"]
        checks.extend(probes.checks)
        connections.extend(probes.connections)
    report = {"phase": args.phase, "checks": checks, "connections": connections}
    print(json.dumps(report, sort_keys=True), flush=True)
    return 1 if any(c["status"] == "failed" for c in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
