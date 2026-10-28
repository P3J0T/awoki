from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))

from network_monitor.events import EventLog, FlowNormalizer, parse_conntrack, safe_record
from network_monitor.gateway import CHAIN, CLEAN_ENV, TAG, Gateway, RedirectRules, build_identity, read_status, relay_command, relay_healthy, relay_ports_available, sing_box_config


def flow(event="NEW", transport="tcp", port=443, redirected=False, ipv6=False, counters=False, flow_id=123):
    src, dst = ("fd00::2", "fd00::3") if ipv6 else ("172.20.0.2", "172.20.0.3")
    reply_src = ("::1" if ipv6 else "127.0.0.1") if redirected else dst
    reply_port = 15080 if redirected else port
    counts1 = " packets=4 bytes=400" if counters else ""
    counts2 = " packets=5 bytes=700" if counters else ""
    proto = {"tcp": 6, "udp": 17, "icmp": 1, "icmpv6": 58, "unknown": 254}[transport]
    tuples = f"src={src} dst={dst} sport=42100 dport={port}{counts1} src={reply_src} dst={src} sport={reply_port} dport=42100{counts2}"
    if transport in ("icmp", "icmpv6"):
        tuples = f"src={src} dst={dst} type=8 code=0 id=42{counts1} src={dst} dst={src} type=0 code=0 id=42{counts2}"
    return f"[1792319462.123456] [{event:>7}] {'ipv6' if ipv6 else 'ipv4'} {10 if ipv6 else 2} {transport} {proto} 120 SYN_SENT {tuples} mark=0 id={flow_id}\n"


class FakeIptables:
    def __init__(self, family="ipv4"):
        self.binary = "iptables" if family == "ipv4" else "ip6tables"
        self.chains = {"OUTPUT": []}
        self.commands = []
        self.fail_recent = False

    def __call__(self, argv):
        self.commands.append(argv)
        assert argv[:5] == [self.binary, "-w", "1", "-t", "nat"]
        action, *remaining = argv[5:]
        chain = remaining[0] if remaining else None
        rest = remaining[1:]
        code, output = 0, ""
        if action == "-S":
            if chain is None:
                import shlex
                output = "\n".join(shlex.join(["-A", name, *rule]) for name, rules in self.chains.items() for rule in rules)
            elif chain not in self.chains:
                code = 1
            else:
                import shlex
                output = "\n".join(shlex.join(["-A", chain, *rule]) for rule in self.chains[chain])
        elif action == "-N":
            if chain in self.chains:
                code = 1
            else:
                self.chains[chain] = []
        elif action == "-A":
            if "--to-ports" in rest and ("-p" not in rest or rest[rest.index("-p") + 1] not in ("tcp", "udp", "sctp", "dccp")):
                # iptables rejects a port-redirect target without its transport.
                code = 2
            elif self.fail_recent and "recent" in rest:
                code = 1
            else:
                self.chains[chain].append(rest)
        elif action == "-D":
            self.chains[chain].remove(rest)
        elif action == "-X":
            if chain not in self.chains or self.chains[chain] or any("-j" in rule and rule[rule.index("-j") + 1] == chain for rules in self.chains.values() for rule in rules):
                code = 1
            else:
                del self.chains[chain]
        else:
            raise AssertionError(action)
        return subprocess.CompletedProcess(argv, code, output, "untrusted diagnostic must never be logged")


class NetworkMonitorMetadataTests(unittest.TestCase):
    def test_numeric_tcp_and_counts_have_unknown_names_and_process(self):
        record = parse_conntrack(flow("DESTROY", counters=True))
        self.assertEqual(record["original_bytes"], 400)
        self.assertEqual(record["reply_bytes"], 700)
        self.assertEqual(record["flow_id"], 123)
        self.assertIsNone(record["hostname"])
        self.assertIsNone(record["process"])
        self.assertEqual(record["counts_scope"], "network_leg")
        self.assertIsNone(parse_conntrack(flow())["original_bytes"])

    def test_proxy_provenance_comes_from_nat_tuple_not_destination_port(self):
        normalizer = FlowNormalizer()
        self.assertEqual(normalizer.normalize(flow(redirected=True), True)["path"], "proxy")
        self.assertEqual(normalizer.normalize(flow(flow_id=456), True)["path"], "direct")
        self.assertEqual(normalizer.normalize(flow(flow_id=789), False)["path"], "fallback_direct")
        # Preserve fallback at close, even after the relay recovers.
        self.assertEqual(normalizer.normalize(flow("DESTROY", flow_id=789), True)["path"], "fallback_direct")
        self.assertEqual(normalizer.normalize(flow("DESTROY", flow_id=999), False)["path"], "direct")

    def test_udp_dns_icmp_ipv6_and_unknown_protocol_stay_direct(self):
        normalizer = FlowNormalizer()
        for text in (flow(transport="udp", port=53), flow(port=53), flow(transport="icmp"), flow(ipv6=True, port=8080), flow(transport="icmpv6", ipv6=True), flow(transport="unknown", port=0)):
            record = normalizer.normalize(text, False)
            self.assertEqual(record["path"], "direct")
            self.assertIsNone(record["hostname"])
        record = parse_conntrack(flow(transport="icmp", counters=True))
        self.assertEqual(record["flow_id"], 123)
        self.assertEqual(record["icmp_type"], 8)
        self.assertIsNone(record["source_port"])

    def test_ipv6_proxy_and_fallback_provenance_is_family_specific(self):
        normalizer = FlowNormalizer()
        self.assertEqual(normalizer.normalize(flow(ipv6=True, redirected=True), {"ipv4": True, "ipv6": True})["path"], "proxy")
        self.assertEqual(normalizer.normalize(flow(ipv6=True, flow_id=456), {"ipv4": True, "ipv6": False})["path"], "fallback_direct")
        self.assertEqual(normalizer.normalize(flow(flow_id=789), {"ipv4": True, "ipv6": False})["path"], "direct")

    def test_never_copy_payload_headers_credentials_or_error_text(self):
        secret = "SYNTHETIC_SECRET_MUST_NOT_PERSIST"
        line = flow() + f" Authorization: Bearer {secret} Cookie: fixture={secret} url=https://user:{secret}@example.test/private\n"
        result = parse_conntrack(line)
        self.assertNotIn(secret, json.dumps(result))
        self.assertIsNone(parse_conntrack(f"TLS failure while parsing {secret}"))
        self.assertIsNone(parse_conntrack("x" * 8193))
        record = safe_record({"event": "flow_start", "transport": "tcp", "header": secret, "error": secret, "payload": secret, "hostname": "invented.test", "process": "invented_process", "destination_ip": secret, "reason": "unsafe raw error detail"})
        self.assertNotIn(secret, json.dumps(record))
        self.assertIsNone(record["hostname"])
        self.assertIsNone(record["process"])
        self.assertNotIn("reason", record)

    def test_bounded_cache_and_control_flow_accounting(self):
        normalizer = FlowNormalizer(limit=2)
        for identity in range(5):
            normalizer.normalize(flow(flow_id=identity), True)
        self.assertEqual(len(normalizer.paths), 2)
        self.assertEqual(normalizer.evictions, 3)
        control = flow(port=15081).replace("dst=172.20.0.3", "dst=127.0.0.1")
        self.assertEqual(normalizer.normalize(control, True)["path"], "direct")
        self.assertEqual(normalizer.ignored_control_events, 0)

    def test_duration_requires_observed_new_and_surviving_cache_entry(self):
        tick = [10.0]
        normalizer = FlowNormalizer(limit=1, clock=lambda: tick[0])
        self.assertEqual(normalizer.normalize(flow(), True)["observed_duration_ms"], 0)
        tick[0] += 1.25
        self.assertEqual(normalizer.normalize(flow("DESTROY"), True)["observed_duration_ms"], 1250)
        self.assertIsNone(normalizer.normalize(flow("DESTROY", flow_id=444), True)["observed_duration_ms"])
        normalizer.normalize(flow(flow_id=1), True)
        normalizer.normalize(flow(flow_id=2), True)
        self.assertIsNone(normalizer.normalize(flow("DESTROY", flow_id=1), True)["observed_duration_ms"])

    def test_udp_on_local_control_ports_is_monitored(self):
        normalizer = FlowNormalizer()
        for port in (15081, 15082):
            for ipv6 in (False, True):
                destination = "::1" if ipv6 else "127.0.0.1"
                original = "fd00::3" if ipv6 else "172.20.0.3"
                text = flow(transport="udp", port=port, ipv6=ipv6).replace(original, destination)
                record = normalizer.normalize(text, True)
                self.assertEqual(record["path"], "direct")
                self.assertEqual(record["destination_ip"], destination)
                self.assertEqual(record["destination_port"], port)
        self.assertEqual(normalizer.ignored_control_events, 0)

    def test_recycled_tuple_new_resets_unknown_id_path_and_duration(self):
        tick = [10.0]
        normalizer = FlowNormalizer(clock=lambda: tick[0])
        missing_id = flow().replace(" id=123", "")
        self.assertEqual(normalizer.normalize(missing_id, False)["path"], "fallback_direct")
        tick[0] += 10
        record = normalizer.normalize(missing_id, True)
        self.assertEqual(record["path"], "direct")
        self.assertEqual(record["observed_duration_ms"], 0)

    def test_rotating_human_and_json_logs_are_bounded_and_parseable(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            sink = EventLog(Path(directory), "fixture", max_bytes=1024, backups=2)
            for index in range(30):
                sink.emit(**FlowNormalizer().normalize(flow(flow_id=index), True))
            files = sorted(Path(directory).glob("activity.*"))
            self.assertEqual(len(files), 6)
            for file in files:
                self.assertLessEqual(file.stat().st_size, 1024)
                if "jsonl" in file.name:
                    for line in file.read_text().splitlines():
                        self.assertEqual(json.loads(line)["workload"], "fixture")
            self.assertIn("hostname=unknown process=unknown", (Path(directory) / "activity.log").read_text())

    def test_unwritable_logs_count_loss_without_raising(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            blocked = Path(directory) / "file"
            blocked.write_text("not a directory")
            sink = EventLog(blocked, "fixture")
            sink.emit(event="gateway_transition", path="fallback_direct", reason="relay_exited")
            self.assertEqual(sink.failed_records, 1)
            self.assertFalse(sink.persistence_ok)

    def test_partial_disk_write_is_rolled_back_before_logging_recovers(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            sink = EventLog(Path(directory), "fixture")
            real_write = os.write
            calls = [0]

            def partial_then_full(fd, data):
                calls[0] += 1
                if calls[0] == 1:
                    return real_write(fd, data[:10])
                raise OSError("synthetic full disk")

            with patch("network_monitor.events.os.write", side_effect=partial_then_full):
                sink.emit(event="gateway_start", reason="monitor_only")
            self.assertEqual((Path(directory) / "activity.jsonl").read_text(), "")
            self.assertFalse(sink.persistence_ok)
            sink.emit(event="gateway_start", reason="monitor_only")
            self.assertTrue(sink.persistence_ok)
            json.loads((Path(directory) / "activity.jsonl").read_text())


class NetworkMonitorRulesTests(unittest.TestCase):
    def test_rules_expire_and_only_intercept_tcp_80_443(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeIptables()
            lease = Path(directory) / "lease"
            rules = RedirectRules(fake, lease)
            rules.enable()
            self.assertTrue(rules.enabled)
            self.assertEqual(lease.read_text(), "+0.0.0.0\n")
            jump = fake.chains["OUTPUT"][0]
            self.assertEqual(jump[jump.index("--dports") + 1], "80,443")
            chain = fake.chains[CHAIN]
            self.assertIn("--uid-owner", chain[0])
            self.assertIn("65532", chain[0])
            self.assertIn("--rcheck", chain[1])
            self.assertEqual(chain[1][chain[1].index("-p") + 1], "tcp")
            self.assertNotIn("--update", chain[1])
            self.assertEqual(chain[1][chain[1].index("--seconds") + 1], "2")
            self.assertEqual(chain[1][chain[1].index("--mask") + 1], "0.0.0.0")
            self.assertNotIn("DROP", str(fake.commands))
            self.assertNotIn("REJECT", str(fake.commands))
            self.assertNotIn("-F", str(fake.commands))
            self.assertNotIn("-P", str(fake.commands))

    def test_duplicate_cleanup_preserves_unowned_firewall_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeIptables()
            foreign = ["-p", "udp", "-j", "SOMEONE_ELSE"]
            fake.chains["OUTPUT"].append(foreign)
            rules = RedirectRules(fake, Path(directory) / "lease")
            rules.enable()
            fake.chains["OUTPUT"].append(list(fake.chains["OUTPUT"][-1]))
            self.assertTrue(rules.cleanup())
            self.assertEqual(fake.chains["OUTPUT"], [foreign])
            self.assertNotIn(CHAIN, fake.chains)

    def test_unsupported_recent_or_unwritable_lease_leaves_no_jump(self):
        with tempfile.TemporaryDirectory() as directory:
            for fail_recent in (True, False):
                fake = FakeIptables()
                fake.fail_recent = fail_recent
                rules = RedirectRules(fake, Path(directory) / "missing-parent" / "lease")
                with self.assertRaises((OSError, RuntimeError)):
                    rules.enable()
                self.assertFalse(rules.enabled)
                self.assertEqual(fake.chains["OUTPUT"], [])

    def test_foreign_named_chain_is_preserved_and_never_attached(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeIptables()
            fake.chains[CHAIN] = [["-j", "RETURN"]]
            rules = RedirectRules(fake, Path(directory) / "lease")
            with self.assertRaises(RuntimeError):
                rules.enable()
            self.assertEqual(fake.chains[CHAIN], [["-j", "RETURN"]])
            self.assertEqual(fake.chains["OUTPUT"], [])

    def test_empty_chain_referenced_by_foreign_rule_is_not_repurposed(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeIptables()
            fake.chains[CHAIN] = []
            foreign = ["-p", "udp", "-j", CHAIN]
            fake.chains["OUTPUT"] = [foreign]
            rules = RedirectRules(fake, Path(directory) / "lease")
            with self.assertRaisesRegex(RuntimeError, "foreign_chain_reference"):
                rules.enable()
            self.assertEqual(fake.chains[CHAIN], [])
            self.assertEqual(fake.chains["OUTPUT"], [foreign])

    def test_output_query_error_does_not_claim_successful_cleanup(self):
        runner = lambda args: subprocess.CompletedProcess(args, 1, "", "synthetic failure")
        with tempfile.TemporaryDirectory() as directory:
            rules = RedirectRules(runner, Path(directory) / "lease")
            self.assertFalse(rules.disable())

    def test_ipv6_rules_have_independent_chain_and_expiring_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeIptables(family="ipv6")
            lease = Path(directory) / "lease6"
            rules = RedirectRules(fake, lease, family="ipv6")
            rules.enable()
            self.assertEqual(lease.read_text(), "+::\n")
            self.assertEqual(rules.chain, "AWOKI_NETMON6")
            chain = fake.chains[rules.chain]
            self.assertEqual(chain[1][chain[1].index("--mask") + 1], "::")
            self.assertEqual(chain[1][chain[1].index("-p") + 1], "tcp")
            self.assertTrue(rules.disable())
            self.assertEqual(lease.read_text(), "-::\n")
            self.assertEqual(fake.chains["OUTPUT"], [])

    def test_attached_rule_is_not_active_after_lease_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            rules = RedirectRules(FakeIptables(), Path(directory) / "lease")
            rules.enable()
            self.assertTrue(rules.active)
            rules.last_refreshed = time.monotonic() - 3
            self.assertTrue(rules.enabled)
            self.assertFalse(rules.active)
            rules.refresh()
            self.assertTrue(rules.active)


class NetworkMonitorSupervisorTests(unittest.TestCase):
    def test_family_rule_failure_does_not_disable_other_family(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            fake4, fake6 = FakeIptables(), FakeIptables(family="ipv6")
            gateway.rules = RedirectRules(fake4, Path(directory) / "lease4")
            gateway.rules6 = RedirectRules(fake6, Path(directory) / "lease6", family="ipv6")
            gateway.ipv6_listener = True
            fake6.fail_recent = True
            gateway._enable_rules()
            self.assertTrue(gateway.rules.enabled)
            self.assertFalse(gateway.rules6.enabled)
            self.assertIn("ipv6_redirect_unavailable", gateway.state()["degraded_components"])
            fake6.fail_recent = False
            gateway._enable_rules()
            self.assertTrue(gateway.rules6.enabled)
            self.assertEqual(gateway.state()["ipv6"], "proxied_tcp_80_443")
            gateway.rules.cleanup()
            fake4.fail_recent = True
            gateway._enable_rules()
            self.assertFalse(gateway.rules.enabled)
            self.assertTrue(gateway.rules6.enabled)
            gateway.fallback("relay_exited")
            self.assertFalse(gateway.rules6.enabled)

    def test_unavailable_ipv6_listener_leaves_ipv6_rules_unattached(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            gateway.rules = RedirectRules(FakeIptables(), Path(directory) / "lease4")
            fake6 = FakeIptables(family="ipv6")
            gateway.rules6 = RedirectRules(fake6, Path(directory) / "lease6", family="ipv6")
            gateway._enable_rules()
            self.assertTrue(gateway.rules.enabled)
            self.assertFalse(gateway.rules6.enabled)
            self.assertEqual(fake6.commands, [])
            self.assertEqual(gateway.ipv6_reason, "ipv6_listener_unavailable")
    def test_reader_exception_is_visible_and_live_process_is_not_enough(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            broken = Mock()
            broken.readline.side_effect = OSError("SYNTHETIC_SECRET_MUST_NOT_PERSIST")
            gateway._read_events(broken)
            self.assertEqual(gateway.counters["collector_reader_failures"], 1)
            self.assertTrue(gateway.collector_ever_failed)
            gateway.collector = Mock()
            gateway.collector.poll.return_value = None
            gateway.collector_threads = [Mock(), Mock()]
            gateway.collector_threads[0].is_alive.return_value = False
            gateway.collector_threads[1].is_alive.return_value = True
            self.assertFalse(gateway._collector_healthy())
            self.assertIn("conntrack_unavailable", gateway.state()["degraded_components"])

    def test_port_conflict_never_spawns_relay_and_closes_probe_sockets(self):
        sockets = [Mock(), Mock()]
        sockets[1].bind.side_effect = OSError("address already in use")
        with patch("network_monitor.gateway.socket.socket", side_effect=sockets):
            self.assertFalse(relay_ports_available())
        self.assertTrue(all(item.close.called for item in sockets))
        gateway = Gateway()
        with patch("network_monitor.gateway.relay_ports_available", return_value=False), patch.object(gateway, "_spawn") as spawn:
            self.assertFalse(gateway._start_relay())
            spawn.assert_not_called()

    def test_forward_probe_handles_partial_reads_and_rejects_wrong_echo_or_stall(self):
        class ProbeSocket:
            def __init__(self, response):
                self.response = response
                self.timeouts = []

            def close(self):
                pass

            def settimeout(self, timeout):
                self.timeouts.append(timeout)

            def sendall(self, data):
                pass

            def recv(self, count):
                # Exercise partial TCP reads throughout the challenge.
                if not self.response:
                    raise socket.timeout()
                result, self.response = self.response[:1], self.response[1:]
                return result

        challenge = b"a" * 16
        for echo, expected in ((challenge, True), (b"b" * 16, False), (b"", False)):
            conn = ProbeSocket(echo)
            with patch("network_monitor.gateway.socket.create_connection", return_value=conn), patch("network_monitor.gateway.os.urandom", return_value=challenge):
                self.assertEqual(relay_healthy(timeout=0.5), expected)
                self.assertTrue(all(0 < item <= 0.5 for item in conn.timeouts))

    def test_build_identity_uses_bounded_validated_image_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "sing-box-version.txt").write_text("sing-box version dev-awoki-6d53d25\nSYNTHETIC_SECRET\n")
            (path / "sing-box-sha256.txt").write_text("a" * 64 + "  /usr/local/bin/sing-box\n")
            (path / "sing-box-source.json").write_text(json.dumps({"repository": "https://github.com/P3J0T/sing-box", "revision": "b" * 40}))
            result = build_identity(path)
            self.assertEqual(result["version"], "dev-awoki-6d53d25")
            self.assertEqual(result["revision"], "b" * 40)
            self.assertNotIn("SYNTHETIC_SECRET", json.dumps(result))

    def test_no_sniff_ech_rejection_tls_or_route_override(self):
        config = sing_box_config()
        self.assertEqual(config["route"], {"final": "direct"})
        self.assertEqual(config["outbounds"], [{"type": "direct", "tag": "direct"}])
        for field in ("sniff", "reject", "tls", "dns", "tun"):
            self.assertNotIn(field, json.dumps(config))
        self.assertNotIn("override", json.dumps(config["inbounds"][0]))
        self.assertEqual(config["inbounds"][0]["type"], "redirect")
        self.assertEqual(config["inbounds"][1]["listen"], "127.0.0.1")
        self.assertEqual(sing_box_config(ipv6=True)["inbounds"][2]["listen"], "::1")

    def test_process_environment_and_uid_are_explicit(self):
        self.assertEqual(set(CLEAN_ENV), {"PATH", "LANG", "LC_ALL", "HOME"})
        command = relay_command(Path("/run/awoki-netmon/sing-box.json"))
        self.assertIn("--reuid=65532", command)
        self.assertIn("--no-new-privs", command)
        self.assertIn("--ambient-caps=-all", command)

    def test_failure_removes_jump_and_reports_existing_stream_limitation(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            gateway.rules = RedirectRules(FakeIptables(), Path(directory) / "lease")
            gateway.rules6 = RedirectRules(FakeIptables(family="ipv6"), Path(directory) / "lease6", family="ipv6")
            gateway.rules.enable()
            gateway.fallback("relay_exited")
            self.assertFalse(gateway.rules.enabled)
            event = json.loads((Path(directory) / "activity.jsonl").read_text().splitlines()[0])
            self.assertEqual(event["path"], "fallback_direct")
            self.assertEqual(event["reason"], "relay_exited")
            self.assertFalse(gateway.state()["existing_stream_replay"])
            self.assertIsNone(gateway.state()["event_loss_count"])

    def test_degraded_status_is_ready_but_stale_status_is_not_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            state = {"pid": os.getpid(), "heartbeat_unix": time.time(), "ready": True, "mode": "degraded_direct", "proxy_active": False}
            path.write_text(json.dumps(state))
            result, healthy = read_status(path)
            self.assertTrue(healthy)
            self.assertEqual(result["mode"], "degraded_direct")
            state.update(heartbeat_unix=time.time() - 30, mode="monitor_ready", proxy_active=True)
            path.write_text(json.dumps(state))
            result, healthy = read_status(path)
            self.assertFalse(healthy)
            self.assertFalse(result["proxy_active"])
            self.assertIn("lease_expired", result["reason"])

    def test_fresh_status_cannot_hide_expired_kernel_lease_after_supervisor_stall(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps({"pid": os.getpid(), "heartbeat_unix": time.time(), "ready": True, "mode": "monitor_ready", "proxy_active": True, "ipv4_proxy_active": True, "ipv6_proxy_active": True, "lease_last_refreshed_monotonic": {"ipv4": time.monotonic() - 3, "ipv6": time.monotonic() - 3}}))
            result, healthy = read_status(path)
            self.assertTrue(result["status_fresh"])
            self.assertFalse(healthy)
            self.assertFalse(result["proxy_active"])
            self.assertEqual(result["mode"], "degraded_direct")
            self.assertEqual(result["reason"], "kernel_lease_expired")
            self.assertEqual(result["ipv6"], "monitored_direct")

    def test_corrupt_status_shape_returns_explicit_degradation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps({"pid": os.getpid(), "heartbeat_unix": time.time(), "lease_last_refreshed_monotonic": "corrupt"}))
            result, healthy = read_status(path)
            self.assertFalse(healthy)
            self.assertEqual(result["mode"], "degraded_direct")

    def test_effective_lease_age_controls_status_and_fallback_attribution(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            gateway.rules = RedirectRules(FakeIptables(), Path(directory) / "lease4")
            gateway.rules.enable()
            gateway.rules.last_refreshed = time.monotonic() - 3
            self.assertFalse(gateway.state()["ipv4_proxy_active"])
            self.assertIn("ipv4_lease_expired", gateway.state()["degraded_components"])
            gateway._read_events(io.BytesIO(flow().encode()))
            event = json.loads((Path(directory) / "activity.jsonl").read_text())
            self.assertEqual(event["path"], "fallback_direct")

    def test_raw_diagnostics_are_never_logged_and_enobufs_is_visible(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            gateway = Gateway()
            gateway.log = EventLog(Path(directory), "fixture")
            gateway._diagnostics(io.BytesIO(b"ENOBUFS: SYNTHETIC_SECRET_MUST_NOT_PERSIST\n"), "collector")
            gateway._diagnostics(io.BytesIO(b"HTTP error Authorization: SYNTHETIC_SECRET_MUST_NOT_PERSIST\n"), "relay")
            raw = (Path(directory) / "activity.jsonl").read_text()
            self.assertNotIn("SYNTHETIC_SECRET", raw)
            self.assertIn("conntrack_enobufs", raw)
            self.assertTrue(gateway.state()["event_loss_known"])


if __name__ == "__main__":
    unittest.main()
