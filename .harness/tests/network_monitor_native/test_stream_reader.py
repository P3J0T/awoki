"""Offline regression for strict interrupted chunked-response detection."""
import contextlib
import http.client
import io
import unittest

from client_probes import Probes


class MemorySocket:
    def __init__(self, data):
        self.data = data

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self.data)


class MemoryConnection:
    def __init__(self, wire):
        self.response = http.client.HTTPResponse(MemorySocket(wire))
        self.response.begin()

    def request(self, *_args, **_kwargs):
        pass

    def getresponse(self):
        return self.response

    def close(self):
        self.response.close()


class StrictStreamReaderTests(unittest.TestCase):
    def probe(self, body):
        wire = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
        probe = Probes("127.0.0.1", "unused-offline")
        connection = MemoryConnection(wire)
        probe.connect = lambda **_kwargs: connection
        with contextlib.redirect_stderr(io.StringIO()):
            return probe.interrupted_stream()

    def test_missing_terminal_chunk_is_explicit_incomplete_read(self):
        result = self.probe(b"9\r\ndata: 0\n\n\r\n")
        self.assertEqual(result["stream_error"], "IncompleteRead")
        self.assertEqual(result["events_before_interruption"], 1)
        self.assertFalse(result["automatic_replay"])

    def test_clean_terminal_chunk_is_not_a_transport_error(self):
        with self.assertRaisesRegex(AssertionError, "without exposing truncated"):
            self.probe(b"9\r\ndata: 0\n\n\r\n0\r\n\r\n")

    def test_failure_before_any_event_is_not_an_interrupted_live_stream(self):
        with self.assertRaises(AssertionError):
            self.probe(b"")


if __name__ == "__main__":
    unittest.main()
