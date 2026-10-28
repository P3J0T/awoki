"""Strictly metadata-only conntrack normalization and bounded log sinks.

No packet socket is opened. Input is conntrack's tuple/counter event format;
unrecognized text is counted and discarded, never copied into a log record.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REDIRECT_PORT = 15080
PROBE_PORT = 15081
ECHO_PORT = 15082
TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EVENT = re.compile(r"\[\s*(NEW|UPDATE|DESTROY)\s*\]")
FAMILY = re.compile(r"\s*(?:ipv4\s+2|ipv6\s+10)\s+")
# Timeout/state fields are optional: naturally expired DESTROY events omit the
# timeout entirely. Stop at the numeric protocol boundary, then read tuples.
PROTO = re.compile(r"\s*([a-z0-9_-]{1,16})\s+([0-9]{1,3})(?=\s)")
PAIRS = re.compile(r"\b(src|dst|sport|dport|packets|bytes|id|type|code)=([^\s]+)")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def number(value: str | None) -> int | None:
    if value is not None and value.isdecimal() and len(value) < 21:
        return int(value)
    return None


def address(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address(value or ""))
    except ValueError:
        return None


def parse_conntrack(line: str) -> dict[str, Any] | None:
    """Read only numeric tuples/counters; ignore unknown fields and all raw text."""
    event = EVENT.search(line)
    if len(line) > 8192 or event is None:
        return None
    header = line[event.end():]
    family = FAMILY.match(header)
    # Commit a recognized extended prefix so a malformed protocol cannot
    # backtrack into interpreting the family name/number as a protocol.
    if family:
        header = header[family.end():]
    protocol = PROTO.match(header)
    if protocol is None:
        return None
    protocol_number = int(protocol[2])
    if protocol_number > 255:
        return None
    values: dict[str, list[str]] = {}
    for key, value in PAIRS.findall(line):
        values.setdefault(key, []).append(value)

    def get(key: str, index: int = 0) -> str | None:
        items = values.get(key, [])
        return items[index] if len(items) > index else None

    source, destination = address(get("src")), address(get("dst"))
    if source is None or destination is None:
        return None
    result: dict[str, Any] = {
        "event": {"NEW": "flow_start", "UPDATE": "flow_update", "DESTROY": "flow_end"}[event[1]],
        "transport": protocol[1],
        "protocol_number": protocol_number,
        "family": "ipv6" if ":" in source else "ipv4",
        "source_ip": source,
        "destination_ip": destination,
        "source_port": number(get("sport")),
        "destination_port": number(get("dport")),
        "reply_source_ip": address(get("src", 1)),
        "reply_source_port": number(get("sport", 1)),
        "original_packets": number(get("packets")),
        "original_bytes": number(get("bytes")),
        "reply_packets": number(get("packets", 1)),
        "reply_bytes": number(get("bytes", 1)),
        # For ICMP the first id is an echo ID, not a conntrack flow ID.
        "flow_id": number(get("id", -1)) if get("id") is not None else None,
        "icmp_type": number(get("type")),
        "icmp_code": number(get("code")),
        "hostname": None,
        "hostname_source": "unknown",
        "process": None,
        "observation": "conntrack",
        "counts_scope": "network_leg",
    }
    # Without -o id ICMP still has an echo ID; do not present that as flow identity.
    if result["transport"] in ("icmp", "icmpv6") and len(values.get("id", [])) < 3:
        result["flow_id"] = None
    for field in ("source_port", "destination_port", "reply_source_port"):
        if result[field] is not None and result[field] > 65535:
            return None
    return result


class FlowNormalizer:
    """Keep the observation at flow creation; bounded state is not a flow census."""

    def __init__(self, limit: int = 10000, clock=time.monotonic):
        self.paths: OrderedDict[tuple, tuple[str, float | None]] = OrderedDict()
        self.limit = limit
        self.clock = clock
        self.evictions = 0
        # Retained status field for compatibility; no port exempts events.
        self.ignored_control_events = 0

    def normalize(self, line: str, proxy_active: bool | dict[str, bool]) -> dict[str, Any] | None:
        record = parse_conntrack(line)
        if record is None:
            return None
        eligible = record["transport"] == "tcp" and record["destination_port"] in (80, 443)
        loopback = "::1" if record["family"] == "ipv6" else "127.0.0.1"
        redirected = eligible and record["reply_source_ip"] == loopback and record["reply_source_port"] == REDIRECT_PORT
        family_active = proxy_active.get(record["family"], False) if isinstance(proxy_active, dict) else proxy_active
        key = tuple(record[field] for field in ("family", "transport", "source_ip", "source_port", "destination_ip", "destination_port", "flow_id"))
        # A new conntrack event is a new lifetime even if a missing/reused flow
        # ID and recycled source port happen to match an old bounded-cache key.
        previous = self.paths.get(key) if record["event"] != "flow_start" else None
        if redirected:
            path = "proxy"
        elif previous is not None:
            path = previous[0]
        elif eligible and not family_active and record["event"] == "flow_start":
            path = "fallback_direct"
        else:
            path = "direct"
        record["path"] = path
        tick = self.clock()
        started = previous[1] if previous is not None else tick if record["event"] == "flow_start" else None
        record["observed_duration_ms"] = max(0, round((tick - started) * 1000)) if started is not None else None
        # Direct observations include the relay's outgoing network leg. Without
        # PID namespace/socket evidence, attributing that leg to a process lies.
        record["attribution"] = "network_namespace"
        if record["event"] == "flow_end":
            self.paths.pop(key, None)
        else:
            self.paths[key] = (path, started)
            self.paths.move_to_end(key)
            if len(self.paths) > self.limit:
                self.paths.popitem(last=False)
                self.evictions += 1
        return record


FLOW_KEYS = {
    "event", "transport", "protocol_number", "family", "source_ip", "source_port", "destination_ip", "destination_port",
    "reply_source_ip", "reply_source_port", "original_packets", "original_bytes", "reply_packets", "reply_bytes",
    "flow_id", "icmp_type", "icmp_code", "hostname", "hostname_source", "process", "observation", "counts_scope",
    "path", "attribution", "reason", "mode", "value", "component", "observed_duration_ms",
}


def safe_record(record: dict[str, Any]) -> dict[str, Any]:
    """Defense in depth: a future caller cannot persist raw errors or payloads."""
    safe: dict[str, Any] = {}
    for key in FLOW_KEYS:
        if key not in record:
            continue
        value = record[key]
        if value is None or isinstance(value, (bool, int)):
            safe[key] = value
        elif isinstance(value, str):
            if key.endswith("_ip"):
                safe[key] = address(value)
            elif TOKEN.fullmatch(value):
                safe[key] = value
    # Name/process attribution is deliberately unavailable in this release.
    if "transport" in safe:
        safe.update(hostname=None, hostname_source="unknown", process=None)
    return safe


class EventLog:
    def __init__(self, directory: Path, workload: str, max_bytes: int = 1048576, backups: int = 3):
        self.directory = directory
        self.workload = workload if TOKEN.fullmatch(workload) else "workload"
        self.max_bytes = max_bytes
        self.backups = backups
        self.lock = threading.Lock()
        self.failed_records = 0
        self.persistence_ok = True

    def _append(self, path: Path, data: bytes) -> None:
        # Refuse symlinks: the log mount must not redirect persistence elsewhere.
        if path.is_symlink():
            raise OSError("symlink log path")
        if path.exists() and path.stat().st_size + len(data) > self.max_bytes:
            oldest = path.with_name(path.name + "." + str(self.backups))
            oldest.unlink(missing_ok=True)
            for index in range(self.backups - 1, 0, -1):
                source = path.with_name(path.name + "." + str(index))
                if source.exists() or source.is_symlink():
                    source.replace(path.with_name(path.name + "." + str(index + 1)))
            path.replace(path.with_name(path.name + ".1"))
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            before = os.lseek(fd, 0, os.SEEK_END)
            pending = memoryview(data)
            try:
                while pending:
                    count = os.write(fd, pending)
                    if count <= 0:
                        raise OSError("short log write")
                    pending = pending[count:]
            except OSError:
                # A partial ENOSPC write must not corrupt the next JSONL record.
                os.ftruncate(fd, before)
                raise
        finally:
            os.close(fd)

    def emit(self, **record: Any) -> None:
        normalized = {"timestamp": now(), "workload": self.workload, **safe_record(record)}
        encoded = (json.dumps(normalized, separators=(",", ":"), sort_keys=True) + "\n").encode()
        fields = [normalized["timestamp"], self.workload, str(normalized.get("event", "event")), str(normalized.get("path", normalized.get("mode", "")))]
        if "transport" in normalized:
            fields += [str(normalized["transport"]), f'{normalized.get("source_ip")}:{normalized.get("source_port")} -> {normalized.get("destination_ip")}:{normalized.get("destination_port")}', "hostname=unknown process=unknown", f'bytes={normalized.get("original_bytes")}/{normalized.get("reply_bytes")} duration_ms={normalized.get("observed_duration_ms")} scope=network_leg']
        elif "reason" in normalized:
            fields.append(str(normalized["reason"]))
        readable = (" ".join(fields) + "\n").encode()
        with self.lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._append(self.directory / "activity.jsonl", encoded)
                self._append(self.directory / "activity.log", readable)
                self.persistence_ok = True
            except OSError:
                self.failed_records += 1
                self.persistence_ok = False
            # Only our allowlisted metadata reaches container stdout; sing-box
            # diagnostics are drained separately without printing their contents.
            try:
                print(readable.decode().rstrip(), flush=True)
            except (BrokenPipeError, OSError):
                pass
