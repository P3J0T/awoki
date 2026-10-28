from __future__ import annotations

import io
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))

from network_monitor.gateway import Gateway, process_state


class CollectorProcessTests(unittest.TestCase):
    def gateway(self):
        gateway = Gateway()
        gateway.collector = Mock(pid=123)
        gateway.collector.poll.return_value = None
        gateway.collector_threads = [Mock(), Mock()]
        for thread in gateway.collector_threads:
            thread.is_alive.return_value = True
        return gateway

    def test_stopped_collector_is_unhealthy_even_when_pid_and_readers_are_alive(self):
        gateway = self.gateway()
        for state in ("T", "t", "Z", "X", "x", None):
            with self.subTest(state=state), patch("network_monitor.gateway.process_state", return_value=state):
                self.assertFalse(gateway._collector_healthy())
                status = gateway.state()
                self.assertTrue(status["collector_alive"])
                self.assertEqual(status["collector_pid"], 123)
                self.assertFalse(status["collector_healthy"])
                self.assertIn("conntrack_unavailable", status["degraded_components"])

    def test_idle_or_running_collector_is_healthy(self):
        gateway = self.gateway()
        for state in ("R", "S", "I"):
            with self.subTest(state=state), patch("network_monitor.gateway.process_state", return_value=state):
                self.assertTrue(gateway._collector_healthy())

    def test_kernel_state_read_is_bounded_and_missing_state_is_unhealthy(self):
        for text, expected in (("Name:\tconntrack\nState:\tT (stopped)\n", "T"),
                               ("Name:\tconntrack\nState:\tt (tracing stop)\n", "t"),
                               ("Name:\tconntrack\nState:\tS (sleeping)\n", "S"),
                               ("Name:\tconntrack\n", None),
                               ("Name:\tconntrack\nState:\t? (unexpected)\n", None),
                               ("X" * 4096 + "\nState:\tR (running)\n", None)):
            with self.subTest(expected=expected):
                handle = Mock(wraps=io.StringIO(text))
                opener = Mock()
                opener.return_value.__enter__ = Mock(return_value=handle)
                opener.return_value.__exit__ = Mock(return_value=False)
                with patch.object(Path, "open", opener):
                    self.assertEqual(process_state(123), expected)
                handle.read.assert_called_once_with(4096)

    def test_missing_unreadable_or_invalid_pid_does_not_raise(self):
        for error in (FileNotFoundError(), PermissionError()):
            with patch.object(Path, "open", side_effect=error):
                self.assertIsNone(process_state(123))
        with patch.object(Path, "open") as opener:
            for pid in (None, 0, -1, True, "123", Mock()):
                self.assertIsNone(process_state(pid))
            opener.assert_not_called()

    def test_dead_collector_has_no_fault_injection_pid(self):
        gateway = self.gateway()
        gateway.collector.poll.return_value = 0
        status = gateway.state()
        self.assertFalse(status["collector_alive"])
        self.assertIsNone(status["collector_pid"])
        self.assertFalse(status["collector_healthy"])


if __name__ == "__main__":
    unittest.main()
