"""Fail-closed acceptance predicates; pure fixtures never stand in for host tests."""
import contextlib
import hashlib
import io
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import native
import test_port


class ConcurrentAttributionTests(unittest.TestCase):
    def exercise_concurrent_gate(self, swapped):
        """Drive the actual port gate with counterexample data, not a host pass.

        Both host ledgers stay correct while MCP returns the other session's
        status. The wire still contains the same unordered session multiset.
        """
        sessions = ['host-session-a', 'host-session-b']
        allocated = iter(sessions)
        states, results = {}, {}
        fixture = SimpleNamespace(errors=[], scripts={}, calls=[], url='http://127.0.0.1:1')
        server = SimpleNamespace(ok=lambda *a: {'data': {'id': next(allocated)}})
        runtime = SimpleNamespace(root='/unused-isolated-fixture', configure=lambda *a, **kw: None,
                                  server=lambda: contextlib.nullcontext(server))
        overlapping = threading.Barrier(2)

        def prompt(server, sid, marker):
            generation = states.get(sid, {}).get('user_turn_generation', 0) + 1
            human = {'id': sid + '-human-' + str(generation)}
            states[sid] = {'last_user_message_id': human['id'], 'user_turn_generation': generation}
            if marker in fixture.scripts:
                tool, args = fixture.scripts[marker].pop(0)
                fixture.calls.append((tool, args))
                attributed = sessions[1 - sessions.index(sid)] if swapped else sid
                results[sid] = [{'tool': 'awoki_' + tool, 'id': sid + '-tool', 'status': 'completed',
                    'output': {'session_key': hashlib.sha256(attributed.encode()).hexdigest()[:32]}}]
                overlapping.wait(timeout=5)
            return human

        calls = [{'method': 'tools/call', 'tool': 'session_work_status',
                  'session_id': sid} for sid in reversed(sessions)]
        with patch.object(native, 'IsolatedAwoki', return_value=contextlib.nullcontext(runtime)), \
             patch.object(native, 'LocalInference', return_value=contextlib.nullcontext(fixture)), \
             patch.object(native, 'prompt_wait', side_effect=prompt), \
             patch.object(native, 'tool_results', side_effect=lambda server, sid: results[sid]), \
             patch.object(test_port, 'wire_calls', return_value=calls), \
             patch.object(test_port, 'ledger', side_effect=lambda runtime, sid: dict(states[sid])), \
             patch.object(test_port, 'settle_ledger', side_effect=lambda runtime, sid, predicate: dict(states[sid])), \
             contextlib.redirect_stdout(io.StringIO()):
            case = test_port.PortAcceptanceTests('test_concurrent_different_sessions_do_not_share_identity_or_ledger')
            case.test_concurrent_different_sessions_do_not_share_identity_or_ledger()
        self.assertTrue(all('session_id' not in args for _, args in fixture.calls))

    def test_correct_concurrent_status_attribution_is_accepted(self):
        self.exercise_concurrent_gate(swapped=False)

    def test_swapped_concurrent_status_attribution_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'originating host session'):
            self.exercise_concurrent_gate(swapped=True)


class AcceptancePredicateTests(unittest.TestCase):
    def test_preexisting_witness_does_not_certify_new_compaction(self):
        gate = getattr(native, 'assert_compaction_transition', None)
        self.assertTrue(callable(gate), 'delta-based compaction gate missing')
        assert callable(gate)
        before = {'compaction_generation': 3, 'last_user_message_id': 'human-1', 'user_turn_generation': 2}
        completed = [{'id': 'compact-new', 'type': 'compaction', 'status': 'completed'}]
        with self.assertRaisesRegex(AssertionError, 'did not advance'):
            gate(before, dict(before), [], completed)
        after = dict(before, compaction_generation=4)
        gate(before, after, [], completed)
        with self.assertRaisesRegex(AssertionError, 'new completed host compaction'):
            gate(before, after, completed, completed)
        for field, value in [('last_user_message_id', 'synthetic-user'), ('user_turn_generation', 3)]:
            with self.subTest(field=field), self.assertRaisesRegex(AssertionError, 'human admission'):
                gate(before, dict(after, **{field: value}), [], completed)


if __name__ == '__main__':
    unittest.main()
