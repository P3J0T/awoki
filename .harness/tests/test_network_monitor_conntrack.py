from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))

from network_monitor.events import FlowNormalizer, parse_conntrack


# Captured from a disposable --network none Docker namespace. Expiring this
# exact synthetic UDP tuple and reusing it produced the timeoutless DESTROY.
DESTROY_UDP = (
    "[1792365575.116257]\t[DESTROY] ipv4     2 udp      17 "
    "src=127.0.0.1 dst=127.0.0.1 sport=36425 dport=14568 "
    "src=127.0.0.1 dst=127.0.0.1 sport=14568 dport=36425 id=831773134"
)


class ConntrackFormattingTests(unittest.TestCase):
    def test_native_timeoutless_expiration_is_a_flow_end(self):
        record = parse_conntrack(DESTROY_UDP)
        self.assertIsNotNone(record)
        self.assertEqual(record["event"], "flow_end")
        self.assertEqual(record["transport"], "udp")
        self.assertEqual(record["protocol_number"], 17)
        self.assertEqual(record["source_port"], 36425)
        self.assertEqual(record["destination_port"], 14568)
        self.assertEqual(record["flow_id"], 831773134)

    def test_optional_timeout_preserves_tcp_udp_and_unknown_protocol_metadata(self):
        for family, source, destination in (("ipv4 2", "127.0.0.1", "127.0.0.1"),
                                             ("ipv6 10", "fd42::2", "fd42::3")):
            for transport, number, state in (("tcp", 6, "TIME_WAIT "), ("udp", 17, ""), ("unknown", 254, "")):
                for timeout in ("", "120 "):
                    with self.subTest(family=family, transport=transport, timeout=timeout):
                        text = (f"[DESTROY] {family} {transport} {number} {timeout}{state}"
                                f"src={source} dst={destination} sport=40123 dport=443 packets=3 bytes=144 "
                                f"src={destination} dst={source} sport=443 dport=40123 packets=4 bytes=256 id=9")
                        record = parse_conntrack(text)
                        self.assertIsNotNone(record)
                        self.assertEqual(record["transport"], transport)
                        self.assertEqual(record["protocol_number"], number)
                        self.assertEqual(record["original_bytes"], 144)
                        self.assertEqual(record["reply_bytes"], 256)
                        self.assertEqual(record["family"], family.split()[0])

    def test_timeoutless_icmp_keeps_echo_identifier_separate_from_flow_id(self):
        for family, protocol, number, request_type, reply_type, source, destination in (
                ("ipv4 2", "icmp", 1, 8, 0, "127.0.0.1", "127.0.0.1"),
                ("ipv6 10", "icmpv6", 58, 128, 129, "fd42::2", "fd42::3")):
            text = (f"[DESTROY] {family} {protocol} {number} "
                    f"src={source} dst={destination} type={request_type} code=0 id=12 packets=1 bytes=40 "
                    f"src={destination} dst={source} type={reply_type} code=0 id=12 packets=1 bytes=40 id=987")
            record = parse_conntrack(text)
            self.assertIsNotNone(record)
            self.assertEqual(record["flow_id"], 987)
            self.assertEqual(record["icmp_type"], request_type)
            self.assertIsNone(record["source_port"])

    def test_expiration_closes_cached_lifetime_before_same_tuple_is_reused(self):
        tick = [10.0]
        normalizer = FlowNormalizer(clock=lambda: tick[0])
        new = DESTROY_UDP.replace("[DESTROY]", "[NEW]").replace("udp      17 ", "udp      17 30 ")
        normalizer.normalize(new, True)
        tick[0] += 2
        ended = normalizer.normalize(DESTROY_UDP, True)
        self.assertEqual(ended["path"], "direct")
        self.assertEqual(ended["observed_duration_ms"], 2000)
        self.assertEqual(len(normalizer.paths), 0)
        tick[0] += 1
        restarted = normalizer.normalize(new, True)
        self.assertEqual(restarted["observed_duration_ms"], 0)

    def test_protocol_number_requires_a_complete_bounded_numeric_token(self):
        for malformed in ("17x", "1700", "256", "-1", "17.0", "1" * 4500):
            with self.subTest(malformed=malformed[:20]):
                self.assertIsNone(parse_conntrack(DESTROY_UDP.replace("udp      17 ", "udp      " + malformed + " ")))


if __name__ == "__main__":
    unittest.main()
