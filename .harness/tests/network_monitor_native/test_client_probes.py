"""Offline guards for bounded, honest native probe outcomes."""
import errno
import unittest
from unittest.mock import patch

from client_probes import DNS_QUERY, Probes, internet_checksum, receive_exact, validate_dns_response
from fixture_server import dns_answer


class FragmentedSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def recv(self, count):
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if len(chunk) > count:
            self.chunks.insert(0, chunk[count:])
        return chunk[:count]


class NativeClientProbeTests(unittest.TestCase):
    def test_framed_read_handles_fragmentation_without_consuming_next_frame(self):
        sock = FragmentedSocket([b"a", b"bcdef"])
        self.assertEqual(receive_exact(sock, 3), b"abc")
        self.assertEqual(receive_exact(sock, 3), b"def")

    def test_truncated_frame_is_a_failure(self):
        with self.assertRaisesRegex(EOFError, "incomplete fixture frame: 2/3"):
            receive_exact(FragmentedSocket([b"ab"]), 3)

    def test_dns_answer_checks_transaction_id_and_entire_frame(self):
        answer = dns_answer(DNS_QUERY)
        validate_dns_response(answer)
        for malformed in (b"\x00\x00" + answer[2:], answer[:-1], answer + b"trailing"):
            with self.subTest(malformed=malformed):
                with self.assertRaisesRegex(AssertionError, "unexpected synthetic DNS"):
                    validate_dns_response(malformed)

    def test_internet_checksum_matches_rfc1071_example(self):
        self.assertEqual(internet_checksum(bytes.fromhex("0001f203f4f5f6f7")), 0x220d)

    def test_only_permission_denial_skips_unprivileged_icmp(self):
        for code, expected in ((errno.EPERM, "skipped"), (errno.EACCES, "skipped"),
                               (errno.EPROTONOSUPPORT, "failed"), (errno.EIO, "failed")):
            with self.subTest(code=code):
                probes = Probes("127.0.0.1", "unused-offline")
                with patch("client_probes.socket.socket", side_effect=OSError(code, "synthetic")):
                    probes.run("icmp", probes.icmp)
                self.assertEqual(probes.checks[0]["status"], expected)
                self.assertEqual(probes.connections, [])


if __name__ == "__main__":
    unittest.main()
