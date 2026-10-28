from __future__ import annotations

import contextlib
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))

from network_monitor import gateway


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now


class EchoSocket:
    """Socket stand-in that checks framing without making a host listener."""

    def __init__(self, *, pieces=(), response=None, receive_error=None, send_error=None, clock=None, receive_delay=0.0, send_delay=0.0):
        self.pieces = list(pieces)
        self.response = response
        self.receive_error = receive_error
        self.send_error = send_error
        self.clock = clock
        self.receive_delay = receive_delay
        self.send_delay = send_delay
        self.sent = []
        self.pending = b""
        self.timeouts = []
        self.read_sizes = []
        self.closed = False

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def sendall(self, data):
        if self.closed:
            raise OSError("closed socket")
        self.sent.append(data)
        if self.clock is not None:
            self.clock.now += self.send_delay
        if self.send_error is not None:
            raise self.send_error
        self.pending += data if self.response is None else self.response

    def recv(self, size):
        if self.closed:
            raise OSError("closed socket")
        self.read_sizes.append(size)
        if self.clock is not None:
            self.clock.now += self.receive_delay
        if self.receive_error is not None:
            raise self.receive_error
        count = min(size, self.pieces.pop(0) if self.pieces else size)
        result, self.pending = self.pending[:count], self.pending[count:]
        return result

    def close(self):
        self.closed = True


class NetworkMonitorHealthConfigTests(unittest.TestCase):
    def test_health_listener_can_only_forward_tcp_to_the_fixed_local_echo(self):
        for ipv6 in (False, True):
            with self.subTest(ipv6=ipv6):
                config = gateway.sing_box_config(ipv6)
                health = next(item for item in config["inbounds"] if item["tag"] == "monitor-health")
                self.assertEqual(health, {
                    "type": "direct", "tag": "monitor-health", "listen": "127.0.0.1",
                    "listen_port": gateway.PROBE_PORT, "network": "tcp",
                    "override_address": "127.0.0.1", "override_port": gateway.ECHO_PORT,
                })
                self.assertFalse(any(item["type"] in ("socks", "mixed", "http") for item in config["inbounds"]))
                # The health fix must not add destination filtering or sniffing.
                self.assertEqual(config["route"], {"final": "direct"})
                self.assertEqual(config["outbounds"], [{"type": "direct", "tag": "direct"}])
                redirect = [item for item in config["inbounds"] if item["tag"] != "monitor-health"]
                expected = [{"type": "redirect", "tag": "monitor-tcp", "listen": "127.0.0.1", "listen_port": gateway.REDIRECT_PORT}]
                if ipv6:
                    expected.append({"type": "redirect", "tag": "monitor-tcp6", "listen": "::1", "listen_port": gateway.REDIRECT_PORT})
                self.assertEqual(redirect, expected)


class NetworkMonitorPersistentHealthTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.create = self.stack.enter_context(patch.object(gateway.socket, "create_connection"))
        self.random = self.stack.enter_context(patch.object(gateway.os, "urandom", return_value=b"a" * 16))
        self.probe = gateway.PersistentRelayProbe(clock=self.clock, max_age=2.0)
        self.addCleanup(self.probe.close)

    def test_reuses_a_healthy_connection_with_a_fresh_challenge_every_time(self):
        conn = EchoSocket()
        self.create.return_value = conn
        self.random.side_effect = [b"a" * 16, b"b" * 16]
        self.assertTrue(self.probe.check(timeout=0.5))
        self.clock.now += 0.3
        self.assertTrue(self.probe.check(timeout=0.5))
        self.create.assert_called_once_with(("127.0.0.1", gateway.PROBE_PORT), timeout=0.5)
        self.assertEqual(conn.sent, [b"a" * 16, b"b" * 16])
        self.assertEqual(self.random.call_args_list, [((16,),), ((16,),)])
        self.assertFalse(conn.closed)

    def test_fragmented_response_is_read_to_exact_frame_size(self):
        conn = EchoSocket(pieces=[4, 1, 11])
        self.create.return_value = conn
        self.assertTrue(self.probe.check())
        self.assertEqual(conn.read_sizes, [16, 12, 11])
        self.assertEqual(conn.sent, [b"a" * 16])
        self.assertEqual(conn.pending, b"")

    def test_wrong_response_closes_and_next_check_uses_a_new_connection(self):
        failed, replacement = EchoSocket(response=b"x" * 16), EchoSocket()
        self.create.side_effect = [failed, replacement]
        self.assertFalse(self.probe.check())
        self.assertTrue(failed.closed)
        self.assertEqual(self.create.call_count, 1)  # Never hide failure with an immediate retry.
        self.assertTrue(self.probe.check())
        self.assertEqual(self.create.call_count, 2)

    def test_eof_closes_and_next_check_recovers(self):
        failed, replacement = EchoSocket(response=b""), EchoSocket()
        self.create.side_effect = [failed, replacement]
        self.assertFalse(self.probe.check())
        self.assertTrue(failed.closed)
        self.assertEqual(failed.read_sizes, [16])
        self.assertEqual(self.create.call_count, 1)
        self.assertTrue(self.probe.check())

    def test_partial_eof_cannot_pass_a_short_echo(self):
        failed = EchoSocket(response=b"a" * 7)
        self.create.return_value = failed
        self.assertFalse(self.probe.check())
        self.assertEqual(failed.read_sizes, [16, 9])
        self.assertTrue(failed.closed)

    def test_io_errors_discard_socket_without_retry(self):
        for failed in (EchoSocket(receive_error=socket.timeout()), EchoSocket(receive_error=OSError()), EchoSocket(send_error=BrokenPipeError())):
            with self.subTest(error=failed.receive_error or failed.send_error):
                self.create.reset_mock()
                self.create.side_effect = [failed, EchoSocket()]
                self.assertFalse(self.probe.check())
                self.assertTrue(failed.closed)
                self.assertEqual(self.create.call_count, 1)
                self.assertTrue(self.probe.check())
                self.probe.close()

    def test_new_connection_failure_is_reported_without_retry(self):
        self.create.side_effect = [ConnectionRefusedError(), EchoSocket()]
        self.assertFalse(self.probe.check())
        self.assertEqual(self.create.call_count, 1)
        self.assertTrue(self.probe.check())

    def test_connection_is_renewed_at_max_age_even_when_existing_stream_works(self):
        first, replacement = EchoSocket(), EchoSocket()
        self.create.return_value = first
        self.assertTrue(self.probe.check())
        self.clock.now = 11.99
        self.assertTrue(self.probe.check())
        self.assertEqual(self.create.call_count, 1)
        self.clock.now = 12.0

        def reconnect(*args, **kwargs):
            self.assertTrue(first.closed, "Renewal must discard the old stream before testing accepts")
            return replacement

        self.create.side_effect = reconnect
        self.assertTrue(self.probe.check())
        self.assertEqual(self.create.call_count, 2)
        self.assertFalse(replacement.closed)

    def test_renewal_failure_does_not_reuse_old_working_stream(self):
        first = EchoSocket()
        self.create.return_value = first
        self.assertTrue(self.probe.check())
        self.clock.now += 2.0
        self.create.side_effect = [ConnectionRefusedError(), EchoSocket()]
        self.assertFalse(self.probe.check())
        self.assertTrue(first.closed)
        self.assertEqual(len(first.sent), 1)
        self.assertEqual(self.create.call_count, 2)
        self.assertTrue(self.probe.check())
        self.assertEqual(self.create.call_count, 3)

    def test_slow_fragments_share_one_deadline_instead_of_resetting_timeout(self):
        conn = EchoSocket(pieces=[1] * 16, clock=self.clock, receive_delay=0.2)
        self.create.return_value = conn
        self.assertFalse(self.probe.check(timeout=0.5))
        self.assertTrue(conn.closed)
        self.assertLessEqual(len(conn.read_sizes), 3)
        self.assertTrue(all(0 < duration <= 0.5 for duration in conn.timeouts))
        self.assertEqual(conn.timeouts, sorted(conn.timeouts, reverse=True))

    def test_connect_time_counts_towards_the_exchange_deadline(self):
        conn = EchoSocket(clock=self.clock, receive_delay=0.02)

        def connect(*args, **kwargs):
            self.clock.now += 0.49
            return conn

        self.create.side_effect = connect
        self.assertFalse(self.probe.check(timeout=0.5))
        self.assertTrue(conn.closed)
        self.assertTrue(conn.timeouts)
        self.assertLessEqual(max(conn.timeouts), 0.011)

    def test_a_complete_but_late_response_is_not_healthy(self):
        conn = EchoSocket(clock=self.clock, receive_delay=0.51)
        self.create.return_value = conn
        self.assertFalse(self.probe.check(timeout=0.5))
        self.assertTrue(conn.closed)

    def test_send_time_cannot_extend_the_exchange_deadline(self):
        conn = EchoSocket(clock=self.clock, send_delay=0.51)
        self.create.return_value = conn
        self.assertFalse(self.probe.check(timeout=0.5))
        self.assertTrue(conn.closed)
        self.assertEqual(conn.read_sizes, [])

    def test_each_reused_exchange_gets_a_new_deadline(self):
        conn = EchoSocket(clock=self.clock, receive_delay=0.3)
        self.create.return_value = conn
        self.assertTrue(self.probe.check(timeout=0.5))
        self.clock.now += 0.3
        self.assertTrue(self.probe.check(timeout=0.5))
        self.assertEqual(self.create.call_count, 1)

    def test_close_is_idempotent_and_next_check_connects_fresh(self):
        first, second = EchoSocket(), EchoSocket()
        self.create.side_effect = [first, second]
        self.assertTrue(self.probe.check())
        self.probe.close()
        self.probe.close()
        self.assertTrue(first.closed)
        self.assertTrue(self.probe.check())
        self.assertEqual(self.create.call_count, 2)


class FrameSocket:
    """Incoming framed data for the echo worker, with deterministic timing."""

    def __init__(self, data=b"", *, actions=(), clock=None, receive_delay=0.0, send_error=None):
        self.pending = data
        self.actions = list(actions)
        self.clock = clock
        self.receive_delay = receive_delay
        self.send_error = send_error
        self.sent = []
        self.sent_at = []
        self.timeouts = []
        self.read_sizes = []
        self.consumed = 0
        self.closed = False
        self.shutdown_called = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def settimeout(self, duration):
        self.timeouts.append(duration)

    def recv(self, size):
        self.read_sizes.append(size)
        if self.clock is not None:
            self.clock.now += self.receive_delay
        if self.actions:
            action = self.actions.pop(0)
            if isinstance(action, BaseException):
                raise action
            self.pending = action + self.pending
        result, self.pending = self.pending[:size], self.pending[size:]
        self.consumed += len(result)
        return result

    def sendall(self, frame):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(frame)
        self.sent_at.append(self.clock() if self.clock is not None else None)

    def shutdown(self, *_):
        self.shutdown_called = True

    def close(self):
        self.closed = True


class NetworkMonitorEchoServerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.clock_patch = patch.object(gateway.time, "monotonic", self.clock)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)

    def server(self, conn=None):
        # Exercise handlers without opening a host network listener or starting threads.
        server = gateway.ProbeServer.__new__(gateway.ProbeServer)
        server.socket = Mock()
        server.stopped = threading.Event()
        server.slots = threading.BoundedSemaphore(8)
        server.connections = set()
        server.lock = threading.Lock()
        server.thread = Mock()
        if conn is not None:
            self.assertTrue(server.slots.acquire(blocking=False))
            server.connections.add(conn)
        return server

    def assert_released(self, server, conn):
        self.assertTrue(conn.closed)
        self.assertNotIn(conn, server.connections)
        self.assertTrue(all(server.slots.acquire(blocking=False) for _ in range(8)))
        self.assertFalse(server.slots.acquire(blocking=False))

    def test_echoes_complete_frames_and_limits_each_connection_to_64(self):
        frames = [bytes([index]) * 16 for index in range(65)]
        conn = FrameSocket(b"".join(frames))
        server = self.server(conn)
        server._handle(conn)
        self.assertEqual(conn.sent, frames[:64])
        self.assertEqual(conn.consumed, 64 * 16)
        self.assertEqual(conn.pending, frames[64])
        self.assert_released(server, conn)

    def test_partial_eof_never_echoes_an_incomplete_frame(self):
        conn = FrameSocket(b"abc")
        server = self.server(conn)
        server._handle(conn)
        self.assertEqual(conn.sent, [])
        self.assert_released(server, conn)

    def test_idle_timeout_is_bounded_and_releases_the_slot(self):
        conn = FrameSocket(actions=[socket.timeout()])
        server = self.server(conn)
        server._handle(conn)
        self.assertTrue(conn.timeouts)
        self.assertGreater(conn.timeouts[0], 0)
        self.assertLessEqual(conn.timeouts[0], 4.0)
        self.assertEqual(conn.sent, [])
        self.assert_released(server, conn)

    def test_partial_frame_has_a_shorter_timeout_than_an_idle_client(self):
        conn = FrameSocket(actions=[b"a", socket.timeout()])
        server = self.server(conn)
        server._handle(conn)
        self.assertEqual(conn.sent, [])
        self.assertGreaterEqual(len(conn.timeouts), 2)
        self.assertLessEqual(conn.timeouts[0], 4.0)
        self.assertTrue(all(0 < duration <= 0.5 for duration in conn.timeouts[1:]))
        self.assert_released(server, conn)

    def test_slow_partial_frame_cannot_renew_the_half_second_budget(self):
        conn = FrameSocket(actions=[b"a"] * 16, clock=self.clock, receive_delay=0.2)
        server = self.server(conn)
        server._handle(conn)
        self.assertEqual(conn.sent, [])
        self.assertLessEqual(len(conn.read_sizes), 4)
        partial_timeouts = conn.timeouts[1:]
        self.assertTrue(partial_timeouts)
        self.assertTrue(all(0 < duration <= 0.5 for duration in partial_timeouts))
        self.assertEqual(partial_timeouts, sorted(partial_timeouts, reverse=True))
        self.assert_released(server, conn)

    def test_complete_frames_cannot_extend_five_second_connection_lifetime(self):
        conn = FrameSocket(b"a" * (100 * 16), clock=self.clock, receive_delay=0.3)
        server = self.server(conn)
        server._handle(conn)
        self.assertTrue(conn.sent)
        self.assertLess(len(conn.sent), 64)
        self.assertTrue(all(instant < 15.0 for instant in conn.sent_at))
        self.assertLessEqual(self.clock.now, 15.31)
        self.assert_released(server, conn)

    def test_write_failure_releases_connection_and_slot(self):
        conn = FrameSocket(b"a" * 16, send_error=BrokenPipeError())
        server = self.server(conn)
        server._handle(conn)
        self.assertEqual(conn.sent, [])
        self.assert_released(server, conn)

    def test_a_ninth_simultaneous_client_is_closed_without_a_worker(self):
        server = self.server()
        clients = [FrameSocket() for _ in range(9)]
        server.socket.accept.side_effect = [(conn, ("127.0.0.1", 40000 + index)) for index, conn in enumerate(clients)] + [OSError()]
        with patch.object(gateway.threading, "Thread") as worker:
            server._serve()
        self.assertEqual(worker.call_count, 8)
        self.assertTrue(clients[-1].closed)
        self.assertEqual(server.connections, set(clients[:8]))
        self.assertFalse(any(conn.closed for conn in clients[:8]))

    def test_worker_creation_failure_releases_resources_and_accepts_more_clients(self):
        for failure_at in ("construct", "start"):
            with self.subTest(failure_at=failure_at):
                server = self.server()
                failed, *clients = [FrameSocket() for _ in range(9)]
                server.socket.accept.side_effect = [(conn, ("127.0.0.1", 40000 + index)) for index, conn in enumerate([failed, *clients])] + [OSError()]
                failed_worker = Mock()
                failed_worker.start.side_effect = RuntimeError("synthetic worker exhaustion")
                with patch.object(gateway.threading, "Thread") as worker:
                    worker.side_effect = [RuntimeError("synthetic worker exhaustion") if failure_at == "construct" else failed_worker, *[Mock() for _ in clients]]
                    server._serve()
                self.assertEqual(worker.call_count, 9)
                self.assertTrue(failed.closed)
                self.assertNotIn(failed, server.connections)
                self.assertEqual(server.connections, set(clients))
                self.assertFalse(any(conn.closed for conn in clients))
                self.assertFalse(server.slots.acquire(blocking=False))

    def test_shutdown_closes_listener_and_all_tracked_client_streams(self):
        server = self.server()
        clients = [FrameSocket(), FrameSocket()]
        server.connections.update(clients)
        server.close()
        self.assertTrue(server.stopped.is_set())
        server.socket.close.assert_called()
        self.assertTrue(all(conn.closed for conn in clients))


if __name__ == "__main__":
    unittest.main()
