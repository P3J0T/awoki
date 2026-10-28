#!/usr/bin/env python3
"""Monitor-only gateway in a workload's shared network namespace.

Only TCP destination ports 80 and 443 are redirected. No filter policy,
DNS rewrite, sniffing, TLS termination, ECH rejection, or workload destination
override is installed. Each IP family's redirect is independently leased; unsupported
families and all other traffic remain direct and use conntrack events.

The redirect has a two-second kernel lease. A dead/stalled supervisor or relay
cannot leave a permanent interception rule in a surviving workload namespace.
Only *new* connections fall back: an existing TCP stream cannot be replayed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    from .events import ECHO_PORT, PROBE_PORT, REDIRECT_PORT, EventLog, FlowNormalizer, now
except ImportError:
    from events import ECHO_PORT, PROBE_PORT, REDIRECT_PORT, EventLog, FlowNormalizer, now

CHAIN = "AWOKI_NETMON"
TAG = "awoki-netmon-v1"
RELAY_UID = 65532
LEASE_SECONDS = 2
RUN_DIR = Path("/run/awoki-netmon")
LOG_DIR = Path("/var/log/awoki-network-monitor")
# Never inherit service credentials, proxy variables, or loader overrides.
CLEAN_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C", "HOME": "/nonexistent"}


def integer_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return max(minimum, min(maximum, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def command(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=CLEAN_ENV, capture_output=True, text=True, timeout=1, check=False)


def build_identity(directory: Path = Path("/usr/local/share")) -> dict[str, str | None]:
    """Read bounded build records, never run or print arbitrary version output."""
    result: dict[str, str | None] = {"version": None, "sha256": None, "repository": None, "revision": None}
    try:
        with (directory / "sing-box-version.txt").open() as handle:
            first = handle.readline(256).strip()
        match = re.fullmatch(r"sing-box version ([A-Za-z0-9_.+-]{1,100})", first)
        if match:
            result["version"] = match[1]
    except OSError:
        pass
    try:
        with (directory / "sing-box-sha256.txt").open() as handle:
            digest = handle.read(64)
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            result["sha256"] = digest
    except OSError:
        pass
    try:
        with (directory / "sing-box-source.json").open() as handle:
            source = json.loads(handle.read(1024))
        if source.get("repository") == "https://github.com/P3J0T/sing-box" and re.fullmatch(r"[0-9a-f]{40}", str(source.get("revision", ""))):
            result.update(repository=source["repository"], revision=source["revision"])
    except (OSError, ValueError, AttributeError):
        pass
    return result


def accounting_enabled() -> bool | None:
    try:
        return Path("/proc/sys/net/netfilter/nf_conntrack_acct").read_text().strip() == "1"
    except OSError:
        return None


def process_state(pid: int | None) -> str | None:
    """Read a bounded kernel state; a live PID can still be stopped indefinitely."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        with (Path("/proc") / str(pid) / "status").open(encoding="ascii", errors="replace") as handle:
            status = handle.read(4096)
    except OSError:
        return None
    for line in status.splitlines():
        match = re.fullmatch(r"State:\s+([RSDTtZXxKWPIN])(?:\s+.*)?", line)
        if match:
            return match[1]
    return None


class RedirectRules:
    """Manage only tagged rules in this container's namespace, never host rules."""

    def __init__(self, runner=command, lease_file: Path | None = None, family: str = "ipv4"):
        if family not in ("ipv4", "ipv6"):
            raise ValueError("unsupported family")
        self.family = family
        self.chain = CHAIN if family == "ipv4" else CHAIN + "6"
        self.binary = "iptables" if family == "ipv4" else "ip6tables"
        self.lease_address = "0.0.0.0" if family == "ipv4" else "::"
        self.runner = runner
        self.lease_file = lease_file or Path("/proc/net/xt_recent") / self.chain
        self.enabled = False
        self.last_refreshed = 0.0

    @property
    def active(self) -> bool:
        """Effective interception requires a fresh lease, not merely an attachment."""
        return self.enabled and 0 <= time.monotonic() - self.last_refreshed < LEASE_SECONDS

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return self.runner([self.binary, "-w", "1", "-t", "nat", *args])

    @staticmethod
    def _owned(rule: list[str]) -> bool:
        return "--comment" in rule and rule[rule.index("--comment") + 1] == TAG

    def _rules(self, chain: str | None = None) -> list[list[str]]:
        result = self._run("-S", *([chain] if chain else []))
        if result.returncode:
            if chain == self.chain:
                return []  # A not-yet-created owned chain is expected at startup.
            raise RuntimeError("iptables_query_failed")
        return [shlex.split(line) for line in result.stdout.splitlines() if line.startswith("-A ")]

    def disable(self) -> bool:
        """Remove every owned jump, including duplicates left by an interrupted run."""
        self.enabled = False
        ok = True
        try:
            # Expire the lease before commands, even if the xtables lock is busy.
            if self.lease_file.exists():
                self.lease_file.write_text("-" + self.lease_address + "\n", encoding="ascii")
        except OSError:
            ok = False  # No refresh means the kernel lease still expires shortly.
        try:
            for rule in self._rules("OUTPUT"):
                if self._owned(rule) and "-j" in rule and rule[rule.index("-j") + 1] == self.chain:
                    ok = self._run("-D", *rule[1:]).returncode == 0 and ok
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, RuntimeError):
            return False
        return ok

    def cleanup(self) -> bool:
        ok = self.disable()
        try:
            rules = self._rules(self.chain)
            for rule in rules:
                if self._owned(rule):
                    ok = self._run("-D", *rule[1:]).returncode == 0 and ok
            if all(self._owned(rule) for rule in rules):
                self._run("-X", self.chain)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, RuntimeError):
            return False
        return ok

    def refresh(self) -> None:
        # rcheck (never update) ensures workload packets cannot extend the lease.
        self.lease_file.write_text("+" + self.lease_address + "\n", encoding="ascii")
        self.last_refreshed = time.monotonic()

    def enable(self) -> None:
        self.cleanup()
        try:
            if any("-j" in rule and rule[rule.index("-j") + 1] == self.chain and not self._owned(rule) for rule in self._rules()):
                raise RuntimeError("foreign_chain_reference")
            if self._rules(self.chain):
                raise RuntimeError("foreign_chain_rules")
            created = self._run("-N", self.chain)
            if created.returncode:
                # An empty chain may already exist after an interrupted cleanup.
                if self._run("-S", self.chain).returncode:
                    raise RuntimeError("iptables_unavailable")
            rules = [
                ["-A", self.chain, "-m", "owner", "--uid-owner", str(RELAY_UID), "-m", "comment", "--comment", TAG, "-j", "RETURN"],
                ["-A", self.chain, "-p", "tcp", "-m", "multiport", "--dports", "80,443", "-m", "recent", "--rcheck", "--seconds", str(LEASE_SECONDS), "--name", self.chain, "--rsource", "--mask", self.lease_address, "-m", "comment", "--comment", TAG, "-j", "REDIRECT", "--to-ports", str(REDIRECT_PORT)],
            ]
            for rule in rules:
                if self._run(*rule).returncode:
                    raise RuntimeError("redirect_lease_unavailable")
            self.refresh()  # Lease support/writability required BEFORE attachment.
            if self._run("-A", "OUTPUT", "-p", "tcp", "-m", "multiport", "--dports", "80,443", "-m", "comment", "--comment", TAG, "-j", self.chain).returncode:
                raise RuntimeError("redirect_install_failed")
            self.enabled = True
        except BaseException:
            self.cleanup()
            raise


def sing_box_config(ipv6: bool = False) -> dict[str, Any]:
    config = {
        "log": {"level": "warn", "timestamp": False},
        "inbounds": [
            {"type": "redirect", "tag": "monitor-tcp", "listen": "127.0.0.1", "listen_port": REDIRECT_PORT},
            {"type": "direct", "tag": "monitor-health", "listen": "127.0.0.1", "listen_port": PROBE_PORT,
             "network": "tcp", "override_address": "127.0.0.1", "override_port": ECHO_PORT},
        ],
        "outbounds": [{"type": "direct", "tag": "direct"}],
        "route": {"final": "direct"},
    }
    if ipv6:
        config["inbounds"].append({"type": "redirect", "tag": "monitor-tcp6", "listen": "::1", "listen_port": REDIRECT_PORT})
    return config


def relay_command(config: Path) -> list[str]:
    return ["setpriv", "--reuid=" + str(RELAY_UID), "--regid=" + str(RELAY_UID), "--clear-groups", "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs", "sing-box", "run", "-c", str(config)]


class ProbeServer:
    """Bounded local echo endpoint; no body, peer identity or challenge is logged."""

    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind(("127.0.0.1", ECHO_PORT))
            self.socket.listen(8)
        except OSError:
            self.socket.close()
            raise
        self.socket.settimeout(0.2)
        self.stopped = threading.Event()
        self.slots = threading.BoundedSemaphore(8)
        self.lock = threading.Lock()
        self.connections: set[socket.socket] = set()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self.stopped.is_set():
            try:
                conn, _ = self.socket.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self.slots.acquire(blocking=False):
                conn.close()
                continue
            with self.lock:
                if self.stopped.is_set():
                    conn.close()
                    self.slots.release()
                    return
                self.connections.add(conn)
            try:
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
            except RuntimeError:
                # A temporary thread/resource shortage must not orphan the
                # accepted socket or permanently consume one of the slots.
                conn.close()
                with self.lock:
                    self.connections.discard(conn)
                self.slots.release()

    def _handle(self, conn: socket.socket) -> None:
        end = time.monotonic() + 5.0

        def remaining(deadline: float) -> float:
            duration = min(deadline, end) - time.monotonic()
            if duration <= 0 or self.stopped.is_set():
                raise TimeoutError("probe deadline")
            return duration

        try:
            for _ in range(64):
                conn.settimeout(remaining(time.monotonic() + 4.0))
                frame = conn.recv(16)
                if not frame:
                    return
                deadline = time.monotonic() + 0.5
                while len(frame) < 16:
                    conn.settimeout(remaining(deadline))
                    part = conn.recv(16 - len(frame))
                    if not part:
                        return
                    frame += part
                conn.settimeout(remaining(deadline))
                conn.sendall(frame)
        except OSError:
            pass
        finally:
            conn.close()
            with self.lock:
                self.connections.discard(conn)
            self.slots.release()

    def close(self) -> None:
        self.stopped.set()
        self.socket.close()
        with self.lock:
            for conn in self.connections:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
        self.thread.join(timeout=0.5)


class PersistentRelayProbe:
    """Fresh challenges on a bounded-lived stream; periodically recheck accepts."""

    def __init__(self, clock=time.monotonic, max_age: float = 2.0):
        self.clock = clock
        self.max_age = max_age
        self.socket: socket.socket | None = None
        self.opened = 0.0

    def close(self) -> None:
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket = None

    def check(self, timeout: float = 0.5) -> bool:
        start = self.clock()
        deadline = start + timeout

        def remaining() -> float:
            duration = deadline - self.clock()
            if duration <= 0:
                raise TimeoutError("probe deadline")
            return duration

        try:
            if self.socket is not None and not 0 <= start - self.opened < self.max_age:
                self.close()
            if self.socket is None:
                self.socket = socket.create_connection(("127.0.0.1", PROBE_PORT), timeout=timeout)
                self.opened = start
            challenge = os.urandom(16)
            self.socket.settimeout(remaining())
            self.socket.sendall(challenge)
            response = b""
            while len(response) < 16:
                self.socket.settimeout(remaining())
                part = self.socket.recv(16 - len(response))
                if not part:
                    raise OSError("closed probe")
                response += part
            if response != challenge or self.clock() >= deadline:
                raise OSError("invalid probe response")
            return True
        except OSError:
            self.close()
            return False


def relay_healthy(timeout: float = 0.5) -> bool:
    """One-shot diagnostic; the gateway reuses its own bounded-lived probe."""
    probe = PersistentRelayProbe()
    try:
        return probe.check(timeout)
    finally:
        probe.close()


def relay_ports_available(ipv6: bool = False) -> bool:
    """Reject existing listeners before probing; never mistake one for our relay."""
    reserved = []
    try:
        for port in ((REDIRECT_PORT,) if ipv6 else (REDIRECT_PORT, PROBE_PORT)):
            candidate = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_STREAM)
            reserved.append(candidate)
            candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            candidate.bind(("::1" if ipv6 else "127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        for candidate in reserved:
            candidate.close()


class Gateway:
    def __init__(self):
        self.log = EventLog(LOG_DIR, os.environ.get("AWOKI_NETMON_WORKLOAD", "workload"), integer_env("AWOKI_NETMON_LOG_MAX_BYTES", 1048576, 1024, 104857600), integer_env("AWOKI_NETMON_LOG_BACKUPS", 3, 1, 10))
        self.rules = RedirectRules()
        self.rules6 = RedirectRules(family="ipv6")
        self.ipv6_listener = False
        self.ipv6_reason = "ipv6_starting"
        self.flows = FlowNormalizer()
        self.stop = threading.Event()
        self.relay: subprocess.Popen | None = None
        self.collector: subprocess.Popen | None = None
        self.collector_threads: list[threading.Thread] = []
        self.probe: ProbeServer | None = None
        self.forward_probe = PersistentRelayProbe()
        self.restart_delay = integer_env("AWOKI_NETMON_RESTART_DELAY", 5, 1, 300)
        self.reason = "starting"
        self.ready = False
        self.started_at = now()
        self.counters = {"observed_flow_events": 0, "unparsed_lines": 0, "oversize_lines": 0, "conntrack_enobufs": 0, "collector_diagnostic_lines": 0, "relay_diagnostic_lines": 0, "collector_restarts": 0, "collector_reader_failures": 0, "relay_reader_failures": 0}
        self.collector_ever_failed = False
        self.status_ok = True
        self.proxy_verified = False
        self.build = build_identity()
        self.accounting = accounting_enabled()

    def _spawn(self, args: list[str]) -> subprocess.Popen:
        return subprocess.Popen(args, env=CLEAN_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)

    def _diagnostics(self, stream, source: str) -> None:
        # Bound memory, discard source text, persist only controlled categories.
        try:
            while True:
                chunk = stream.readline(8193)
                if not chunk:
                    return
                self.counters[source + "_diagnostic_lines"] += 1
                if source == "collector" and (b"ENOBUFS" in chunk or b"No buffer space" in chunk):
                    self.counters["conntrack_enobufs"] += 1
                    self.collector_ever_failed = True
                    self.log.emit(event="observation_gap", component="conntrack", reason="conntrack_enobufs")
        except Exception:
            self.counters[source + "_reader_failures"] += 1
            if source == "collector":
                self.collector_ever_failed = True
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _read_events(self, stream) -> None:
        try:
            while not self.stop.is_set():
                raw = stream.readline(8193)
                if not raw:
                    return
                if len(raw) > 8192:
                    self.counters["oversize_lines"] += 1
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(8193)
                    continue
                record = self.flows.normalize(raw.decode("ascii", errors="replace"), {"ipv4": self.rules.active, "ipv6": self.rules6.active})
                if record is None:
                    self.counters["unparsed_lines"] += 1
                    continue
                self.counters["observed_flow_events"] += 1
                self.log.emit(**record)
        except Exception:
            # No traceback can accidentally copy a future parser's raw input.
            self.counters["collector_reader_failures"] += 1
        finally:
            if not self.stop.is_set():
                self.collector_ever_failed = True
            try:
                stream.close()
            except OSError:
                pass

    def _collector_healthy(self) -> bool:
        return bool(self.collector is not None and self.collector.poll() is None
                    and len(self.collector_threads) == 2 and all(thread.is_alive() for thread in self.collector_threads)
                    and process_state(self.collector.pid) not in (None, "T", "t", "Z", "X", "x"))

    def _start_collector(self) -> None:
        self.collector = self._spawn(["conntrack", "-E", "-e", "NEW,UPDATES,DESTROY", "-o", "timestamp,extended,id", "-b", "1048576"])
        self.collector_threads = [threading.Thread(target=self._read_events, args=(self.collector.stdout,), daemon=True), threading.Thread(target=self._diagnostics, args=(self.collector.stderr, "collector"), daemon=True)]
        for thread in self.collector_threads:
            thread.start()

    def _start_relay(self) -> bool:
        self.forward_probe.close()
        if not relay_ports_available():
            return False
        self.ipv6_listener = relay_ports_available(ipv6=True)
        config = RUN_DIR / "sing-box.json"
        config.write_text(json.dumps(sing_box_config(ipv6=self.ipv6_listener)) + "\n", encoding="utf-8")
        config.chmod(0o644)
        self.relay = self._spawn(relay_command(config))
        threading.Thread(target=self._diagnostics, args=(self.relay.stdout, "relay"), daemon=True).start()
        threading.Thread(target=self._diagnostics, args=(self.relay.stderr, "relay"), daemon=True).start()
        deadline = time.monotonic() + 5
        while not self.stop.is_set() and time.monotonic() < deadline:
            if self.relay.poll() is not None:
                return False
            if self.forward_probe.check() and self.relay.poll() is None:
                return True
            self.stop.wait(0.1)
        return False

    @staticmethod
    def _kill(process: subprocess.Popen | None) -> bool:
        if process is not None and process.poll() is None:
            try:
                process.kill()  # Also works when the process was SIGSTOPped.
                process.wait(timeout=1)
            except ProcessLookupError:
                return True
            except (OSError, subprocess.TimeoutExpired):
                return False
        return True

    def fallback(self, reason: str) -> None:
        self.forward_probe.close()
        was_active = self.rules.enabled or self.rules6.enabled
        removed = self.rules.disable()
        removed6 = self.rules6.disable()
        self.proxy_verified = False
        if reason != self.reason or was_active:
            self.log.emit(event="gateway_transition", mode="degraded_direct", path="fallback_direct", reason=reason)
            if not removed or not removed6:
                self.log.emit(event="gateway_transition", mode="degraded_direct", reason="rule_cleanup_pending_lease_expiry")
        self.reason = reason
        self.ipv6_reason = reason

    def _enable_rules(self) -> None:
        for rules, listener in ((self.rules, True), (self.rules6, self.ipv6_listener)):
            if rules.enabled:
                continue
            reason = "monitor_only"
            if not listener:
                reason = "ipv6_listener_unavailable"
            else:
                try:
                    rules.enable()
                except (OSError, subprocess.SubprocessError, RuntimeError):
                    reason = rules.family + "_redirect_unavailable"
            if rules.family == "ipv4":
                previous, self.reason = self.reason, reason
            else:
                previous, self.ipv6_reason = self.ipv6_reason, reason
            if reason != previous:
                self.log.emit(event="family_status", family=rules.family, path="proxy" if rules.enabled else "fallback_direct", reason=reason)

    def state(self) -> dict[str, Any]:
        collector_alive = self.collector is not None and self.collector.poll() is None
        collector_pid = self.collector.pid if collector_alive and isinstance(self.collector.pid, int) else None
        relay_alive = self.relay is not None and self.relay.poll() is None
        active4, active6 = self.rules.active, self.rules6.active
        degraded = []
        if not active4:
            degraded.append("ipv4_lease_expired" if self.rules.enabled else self.reason)
        if not active6:
            degraded.append("ipv6_lease_expired" if self.rules6.enabled else self.ipv6_reason)
        if not self._collector_healthy():
            degraded.append("conntrack_unavailable")
        if self.collector_ever_failed or self.counters["oversize_lines"] or self.counters["unparsed_lines"]:
            degraded.append("observation_gap")
        if not self.log.persistence_ok:
            degraded.append("log_persistence_unavailable")
        if not self.status_ok:
            degraded.append("status_persistence_unavailable")
        return {
            "schema": 1, "workload": self.log.workload, "pid": os.getpid(), "started_at": self.started_at,
            "updated_at": now(), "heartbeat_unix": time.time(), "ready": self.ready,
            "mode": "monitor_ready" if not degraded else "degraded_direct" if not (active4 or active6) else "degraded_monitor",
            "degraded_components": degraded, "reason": self.reason, "proxy_active": active4 or active6,
            "ipv4_proxy_active": active4, "ipv6_proxy_active": active6, "ipv6_reason": self.ipv6_reason,
            "lease_last_refreshed_monotonic": {"ipv4": self.rules.last_refreshed if self.rules.enabled else None, "ipv6": self.rules6.last_refreshed if self.rules6.enabled else None},
            "relay_healthy": self.proxy_verified and (active4 or active6), "sing_box_pid": self.relay.pid if relay_alive else None,
            "collector_alive": collector_alive, "collector_pid": collector_pid,
            "collector_healthy": self._collector_healthy(), "ipv6": "proxied_tcp_80_443" if active6 else "monitored_direct", "hostname_observation": "unavailable",
            "new_connection_fallback_seconds": LEASE_SECONDS + 1, "existing_stream_replay": False,
            "log_persistence_ok": self.log.persistence_ok, "flow_counts_scope": "network_legs_not_unique_requests",
            "conntrack_accounting_enabled": self.accounting, "sing_box_build": self.build,
            "counts": {**self.counters, "ignored_control_events": self.flows.ignored_control_events, "flow_cache_evictions": self.flows.evictions, "records_not_persisted": self.log.failed_records},
            "event_loss_count": None, "event_loss_known": self.collector_ever_failed or bool(self.counters["oversize_lines"] or self.counters["unparsed_lines"]),
        }

    def _status(self) -> None:
        try:
            pending = RUN_DIR / "status.tmp"
            pending.write_text(json.dumps(self.state(), sort_keys=True) + "\n", encoding="utf-8")
            pending.replace(RUN_DIR / "status.json")
            self.status_ok = True
        except OSError:
            if self.status_ok:
                self.log.emit(event="observation_gap", component="status", reason="status_persistence_unavailable")
            self.status_ok = False

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        self.rules.cleanup()
        self.rules6.cleanup()
        self.log.emit(event="gateway_start", mode="degraded_direct", reason="monitor_only")
        try:
            RUN_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
            self.probe = ProbeServer()
        except OSError:
            self.reason = "local_probe_unavailable"
        next_relay = next_collector = next_family_retry = 0.0
        last_stats = time.monotonic()
        try:
            while not self.stop.is_set():
                tick = time.monotonic()
                if not self._collector_healthy():
                    if tick >= next_collector:
                        if self.collector is not None:
                            self.collector_ever_failed = True
                            self.counters["collector_restarts"] += 1
                            self.log.emit(event="observation_gap", component="conntrack", reason="collector_restarted")
                            self._kill(self.collector)
                        try:
                            self._start_collector()
                        except OSError:
                            self.collector_ever_failed = True
                        self.log.emit(event="observer_status", component="conntrack", reason="collector_start_attempt")
                        next_collector = tick + self.restart_delay
                if self.rules.enabled or self.rules6.enabled:
                    if self.relay is None or self.relay.poll() is not None:
                        self.fallback("relay_exited")
                        next_relay = time.monotonic() + self.restart_delay
                    elif not self.forward_probe.check():
                        self.fallback("relay_forward_probe_failed")
                        self._kill(self.relay)
                        next_relay = time.monotonic() + self.restart_delay
                    else:
                        self.proxy_verified = True
                        for rules in (self.rules, self.rules6):
                            if rules.enabled:
                                try:
                                    rules.refresh()
                                except OSError:
                                    rules.disable()
                                    reason = rules.family + "_lease_refresh_failed"
                                    if rules.family == "ipv4":
                                        self.reason = reason
                                    else:
                                        self.ipv6_reason = reason
                                    self.log.emit(event="family_status", family=rules.family, path="fallback_direct", reason=reason)
                        if tick >= next_family_retry:
                            self._enable_rules()
                            next_family_retry = time.monotonic() + self.restart_delay
                        if not (self.rules.enabled or self.rules6.enabled):
                            self.fallback("redirect_lease_refresh_failed")
                            self._kill(self.relay)
                            next_relay = time.monotonic() + self.restart_delay
                elif tick >= next_relay and self.probe is not None:
                    self._kill(self.relay)
                    try:
                        if not self._start_relay():
                            raise RuntimeError("relay_start_failed")
                        self._enable_rules()
                        if not (self.rules.enabled or self.rules6.enabled):
                            raise RuntimeError("redirect_unavailable")
                        self.proxy_verified = True
                        self.log.emit(event="gateway_transition", mode=self.state()["mode"], path="proxy", reason="relay_ready")
                    except (OSError, subprocess.SubprocessError, RuntimeError):
                        self.fallback("relay_or_redirect_unavailable")
                        self._kill(self.relay)
                    next_relay = time.monotonic() + self.restart_delay
                self.ready = True  # Explicit degradation is ready for direct traffic.
                self._status()
                if time.monotonic() - last_stats >= 30:
                    self.log.emit(event="monitor_counts", component="conntrack", value=self.counters["observed_flow_events"], reason="network_leg_events")
                    last_stats = time.monotonic()
                self.stop.wait(0.2)
        finally:
            self.fallback("gateway_stopping")
            self.rules.cleanup()
            self.rules6.cleanup()
            self._kill(self.relay)
            self._kill(self.collector)
            if self.probe is not None:
                self.probe.close()
            self.ready = False
            self._status()
        return 0


def read_status(path: Path = RUN_DIR / "status.json") -> tuple[dict[str, Any], bool]:
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(status, dict) or not isinstance(status.get("lease_last_refreshed_monotonic", {}), dict) or not isinstance(status.get("degraded_components", []), list):
            raise ValueError("invalid status shape")
        fresh = 0 <= time.time() - float(status["heartbeat_unix"]) < LEASE_SECONDS + 1
        os.kill(int(status["pid"]), 0)
        alive = True
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {"ready": False, "mode": "degraded_direct", "reason": "supervisor_unavailable_or_status_missing"}, False
    status["status_fresh"] = fresh
    status["supervisor_alive"] = alive
    # A stopped supervisor can leave a recent status file whose kernel lease
    # has already expired. Validate each saved refresh time in this same clock
    # domain before claiming that family's redirect is currently effective.
    expired = []
    for family, refreshed in status.get("lease_last_refreshed_monotonic", {}).items():
        if family not in ("ipv4", "ipv6") or refreshed is None:
            continue
        try:
            current = 0 <= time.monotonic() - float(refreshed) < LEASE_SECONDS
        except (TypeError, ValueError):
            current = False
        if not current:
            status[family + "_proxy_active"] = False
            expired.append(family + "_lease_expired")
    if expired:
        status["proxy_active"] = bool(status.get("ipv4_proxy_active") or status.get("ipv6_proxy_active"))
        status["mode"] = "degraded_monitor" if status["proxy_active"] else "degraded_direct"
        status["ready"] = False
        status["relay_healthy"] = False
        status["reason"] = "kernel_lease_expired"
        status["degraded_components"] = list(dict.fromkeys(status.get("degraded_components", []) + expired))
        if not status.get("ipv6_proxy_active"):
            status["ipv6"] = "monitored_direct"
    if not fresh:
        status["ready"] = False
        status["mode"] = "degraded_direct"
        status["proxy_active"] = False
        status["ipv4_proxy_active"] = False
        status["ipv6_proxy_active"] = False
        status["ipv6"] = "monitored_direct"
        status["relay_healthy"] = False
        status["reason"] = "supervisor_heartbeat_stale_lease_expired"
    return status, bool(status.get("ready") and fresh)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "health", "status"))
    args = parser.parse_args()
    if args.command == "run":
        return Gateway().run()
    status, healthy = read_status()
    print(json.dumps(status, sort_keys=True))
    return 0 if args.command == "status" or healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
