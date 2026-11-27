"""Port acceptance. These must stay RED until an actual V2 Awoki plugin passes.

No expectedFailure markers: baseline incompatibility remains a nonzero gate.
Transport/model/MCP fixtures are validated independently in the other modules.
"""
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time
import threading
import unittest
from urllib.parse import urlencode

import native


def ledger(runtime, sid):
    key = hashlib.sha256(sid.encode()).hexdigest()[:32]
    path = runtime.root / '.harness/state/work-ledger' / (key + '.json')
    return json.loads(path.read_text()) if path.exists() else {}


def wire_calls(runtime):
    path = runtime.base / 'mcp-wire.jsonl'
    return [item for line in path.read_text().splitlines()
            if (item := json.loads(line))['method'] == 'tools/call'] if path.exists() else []


def settle_ledger(runtime, sid, predicate):
    deadline = time.monotonic() + 5
    while True:
        state = ledger(runtime, sid)
        if predicate(state) or time.monotonic() > deadline:
            return state
        time.sleep(.05)


class PortAcceptanceTests(unittest.TestCase):
    def test_codemode_injects_session_and_preserves_nested_outcomes(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url, plugin=True, codemode=True)
            with runtime.server() as server:
                sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                fixture.steps.extend([('execute', {'code': 'return await tools.awoki.harness_status({});'}),
                    ('execute', {'code': 'return await tools.awoki.harness_status({session_id: 7});'})])
                admitted = native.prompt_wait(server, sid, 'LOCAL_FIXTURE_CODEMODE_PLUGIN')
                self.assertFalse(fixture.errors, fixture.errors)
                self.assertFalse(fixture.steps, 'Code Mode script not exhausted')
                results = native.tool_results(server, sid)
                self.assertEqual(len(results), 2)
                self.assertEqual(results[0]['metadata']['toolCalls'][0]['status'], 'completed')
                self.assertEqual(results[1]['metadata']['toolCalls'][0]['status'], 'error')
                self.assertTrue(results[1]['metadata']['error'])
                self.assertNotIn('session_id', fixture.calls[0][1]['code'])
                self.assertEqual(wire_calls(runtime), [{'method': 'tools/call', 'tool': 'harness_status', 'session_id': sid}])
                state = settle_ledger(runtime, sid, lambda s: s.get('last_user_message_id') == admitted['id'])
                self.assertEqual(state.get('last_user_message_id'), admitted['id'])
                self.assertEqual(state.get('compaction_generation', 0), 0, 'tool execution fabricated compaction')
                print('PORT_CODEMODE omitted inner session_id injected on real wire; nested success/error distinguished')

    def test_concurrent_different_sessions_do_not_share_identity_or_ledger(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url, plugin=True)
            with runtime.server() as server:
                sessions = [server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id'] for _ in range(2)]
                self.assertNotEqual(*sessions)
                # The real status output contains the key derived by MCP from
                # the injected session. Persisting that output in the originating
                # host session detects swaps that a wire-ID multiset cannot.
                fixture.scripts = {'LOCAL_FIXTURE_CONCURRENT_' + str(i): [('session_work_status', {})] for i in range(2)}
                rendezvous = threading.Barrier(2)
                def prompt(index, session):
                    rendezvous.wait(timeout=5)
                    start = time.monotonic()
                    admission = native.prompt_wait(server, session, 'LOCAL_FIXTURE_CONCURRENT_' + str(index))
                    return start, time.monotonic(), admission
                with ThreadPoolExecutor(max_workers=2) as pool:
                    jobs = [pool.submit(prompt, i, sid)
                            for i, sid in enumerate(sessions)]
                    windows = [job.result(timeout=70) for job in jobs]
                self.assertLess(max(w[0] for w in windows), min(w[1] for w in windows), 'session requests did not overlap')
                admitted = [w[2] for w in windows]
                self.assertFalse(fixture.errors, fixture.errors)
                self.assertTrue(all(not steps for steps in fixture.scripts.values()), 'concurrent calls not exhausted')
                self.assertEqual(len(fixture.calls), 2)
                self.assertTrue(all('session_id' not in args for _, args in fixture.calls),
                                'inference must not supply adapter-injected session identity')
                calls = wire_calls(runtime)
                self.assertEqual(len(calls), 2)
                self.assertTrue(all(call['tool'] == 'session_work_status' for call in calls))
                self.assertCountEqual([call.get('session_id') for call in calls], sessions)
                for sid, human in zip(sessions, admitted):
                    with self.subTest(session=sid):
                        results = native.tool_results(server, sid)
                        self.assertEqual(len(results), 1)
                        self.assertEqual(results[0]['status'], 'completed', native.safe_tool_error(results[0]))
                        self.assertTrue(results[0]['tool'].endswith('session_work_status'))
                        self.assertIsInstance(results[0]['output'], dict)
                        self.assertEqual(results[0]['output'].get('session_key'),
                                         hashlib.sha256(sid.encode()).hexdigest()[:32],
                                         'MCP status output is not attributed to its originating host session')
                        state = settle_ledger(runtime, sid, lambda s: s.get('last_user_message_id') == human['id'])
                        self.assertEqual(state.get('last_user_message_id'), human['id'])
                        self.assertEqual(state.get('user_turn_generation'), 1)
                untouched = ledger(runtime, sessions[1])
                newest = native.prompt_wait(server, sessions[0], 'LOCAL_FIXTURE_FIRST_SESSION_ONLY')
                state = settle_ledger(runtime, sessions[0], lambda s: s.get('last_user_message_id') == newest['id'])
                self.assertEqual(state.get('last_user_message_id'), newest['id'])
                self.assertEqual(state.get('user_turn_generation'), 2)
                self.assertEqual(ledger(runtime, sessions[1]), untouched, 'another session mutation leaked into untouched ledger')
                print('PORT_CONCURRENT two overlapping sessions; real MCP session-key outputs bound to originating host sessions; independent human generations')

    def test_subject_plugin_registers_as_native_v2(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url, plugin=True)
            with runtime.server() as server:
                query = '?' + urlencode({'directory': str(runtime.root)})
                deadline = time.monotonic() + 15
                while True:
                    plugins = server.ok('GET', '/api/plugin' + query)['data']
                    local = [p for p in plugins if p['source']['type'] == 'local']
                    if local or time.monotonic() > deadline:
                        break
                    time.sleep(.1)
                print('PORT_PLUGIN_INVENTORY', json.dumps(local))
                self.assertEqual(len(local), 1, 'subject plugin was not discovered exactly once')
                self.assertEqual(local[0]['state']['status'], 'active', local[0]['state'])
                self.assertTrue(local[0].get('id'), 'native V2 plugin ID absent')

    def test_plugin_injects_real_session_into_mcp_tool_input(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url, plugin=True)
            with runtime.server() as server:
                sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                # This is intentionally omitted by inference, not patched by the fixture.
                fixture.steps.append(('harness_status', {}))
                native.prompt_wait(server, sid, 'LOCAL_FIXTURE_PORT_SESSION_INJECTION')
                self.assertFalse(fixture.errors, fixture.errors)
                self.assertEqual(len(fixture.calls), 1, 'inference did not request actual MCP tool')
                self.assertNotIn('session_id', fixture.calls[0][1])
                results = native.tool_results(server, sid)
                self.assertEqual(len(results), 1, 'real host did not persist MCP execution')
                self.assertEqual(results[0]['status'], 'completed', native.safe_tool_error(results[0]))
                trace = runtime.base / 'mcp-wire.jsonl'
                self.assertTrue(trace.is_file(), 'actual MCP request trace absent')
                calls = [json.loads(line) for line in trace.read_text().splitlines()
                         if json.loads(line)['method'] == 'tools/call']
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].get('session_id'), sid,
                                 'actual MCP request lacks host-injected session_id')

    def test_todo_mirror_compaction_newest_user_restart_continuity(self):
        phases = {'todo_mirror', 'compaction_delta', 'newest_user', 'restart_persistence', 'restart_mcp_read'}
        reached = set()
        try:
            with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
                runtime.configure(fixture.url, plugin=True)
                with runtime.server() as server:
                    sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                    fixture.steps.extend([
                        ('project_open', {'name': 'e2e-only-continuity', 'create_if_missing': True, 'session_id': sid}),
                        ('todowrite', {'todos': [{'content': 'LOCAL_FIXTURE_OLD_PLAN', 'status': 'pending'}]}),
                    ])
                    first = native.prompt_wait(server, sid, 'LOCAL_FIXTURE_USER_ONE')
                    state = settle_ledger(runtime, sid, lambda s: bool(s.get('todos')) and s.get('last_user_message_id') == first['id'])
                    reached.add('todo_mirror')
                    with self.subTest(stage='todo_mirror'):
                        self.assertFalse(fixture.errors, fixture.errors)
                        self.assertFalse(fixture.steps, 'initial script not exhausted')
                        results = native.tool_results(server, sid)
                        self.assertEqual(len(results), 2)
                        self.assertTrue(all(r['status'] == 'completed' for r in results), [native.safe_tool_error(r) for r in results])
                        self.assertTrue(state.get('todos'), 'native TODO completed but durable mirror absent')
                        self.assertEqual(state['todos'][0]['content'], 'LOCAL_FIXTURE_OLD_PLAN')
                        self.assertEqual(state.get('last_user_message_id'), first['id'])
                    generation = state.get('user_turn_generation', 0)
                    reached.add('compaction_delta')
                    with self.subTest(stage='compaction_delta'):
                        # Read both snapshots BEFORE requesting compaction. A preexisting
                        # positive witness cannot satisfy this transition.
                        before = ledger(runtime, sid)
                        messages_before = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
                        server.ok('POST', f'/api/session/{sid}/compact', {})
                        server.ok('POST', f'/api/experimental/session/{sid}/wait', timeout=45)
                        messages_after = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
                        state = settle_ledger(runtime, sid, lambda s: s.get('compaction_generation', 0) > before.get('compaction_generation', 0))
                        native.assert_compaction_transition(before, state, messages_before, messages_after)
                        print('PORT_COMPACTION_DELTA', json.dumps({
                            'before': before.get('compaction_generation', 0), 'after': state.get('compaction_generation', 0),
                            'human_generation_before': before.get('user_turn_generation'),
                            'human_generation_after': state.get('user_turn_generation'),
                            'human_id_unchanged': state.get('last_user_message_id') == before.get('last_user_message_id')}))
                        # Must be checked before admitting a new human.
                        self.assertEqual(state.get('last_user_message_id'), first['id'])
                        self.assertEqual(state.get('user_turn_generation'), generation)
                    reached.add('newest_user')
                    newest = native.prompt_wait(server, sid, 'LOCAL_FIXTURE_NEWEST_USER_OVERRIDE')
                    state = settle_ledger(runtime, sid, lambda s: s.get('last_user_message_id') == newest['id'])
                    with self.subTest(stage='newest_user'):
                        self.assertEqual(state.get('last_user_message_id'), newest['id'], 'newest admitted user not authoritative')
                        self.assertGreater(state.get('user_turn_generation', 0), generation)
                        self.assertTrue(state.get('todos_need_review'), 'old TODO mirror not marked for review')
                        self.assertFalse(fixture.errors, fixture.errors)
                    before_restart = ledger(runtime, sid)
                    old_results = {r['id'] for r in native.tool_results(server, sid)}
                    old_calls = wire_calls(runtime)
                    old_fixture_calls = len(fixture.calls)
                with runtime.server() as server:
                    reached.add('restart_persistence')
                    with self.subTest(stage='restart_persistence'):
                        self.assertEqual(server.ok('GET', f'/api/session/{sid}')['data']['id'], sid)
                        self.assertEqual(ledger(runtime, sid), before_restart, 'restart changed canonical continuity without a human')
                    reached.add('restart_mcp_read')
                    with self.subTest(stage='restart_mcp_read'):
                        fixture.steps.append(('session_work_status', {}))
                        admitted = native.prompt_wait(server, sid, 'LOCAL_FIXTURE_RESTART_STATUS')
                        self.assertFalse(fixture.errors, fixture.errors)
                        self.assertFalse(fixture.steps, 'restart script not exhausted')
                        self.assertEqual(len(fixture.calls), old_fixture_calls + 1, 'restart did not request one new status call')
                        fresh = [r for r in native.tool_results(server, sid) if r['id'] not in old_results]
                        self.assertEqual(len(fresh), 1, 'stale pre-restart tool result cannot certify new read')
                        self.assertTrue(fresh[0]['tool'].endswith('session_work_status'))
                        self.assertEqual(fresh[0]['status'], 'completed', native.safe_tool_error(fresh[0]))
                        self.assertIn('LOCAL_FIXTURE_OLD_PLAN', json.dumps(fresh[0]['output']))
                        self.assertEqual(wire_calls(runtime)[len(old_calls):], [{'method': 'tools/call',
                            'tool': 'session_work_status', 'session_id': sid}])
                        state = settle_ledger(runtime, sid, lambda s: s.get('last_user_message_id') == admitted['id'])
                        self.assertEqual(state.get('last_user_message_id'), admitted['id'])
        finally:
            print('PORT_CONTINUITY_CHECKS attempted=' + ','.join(sorted(reached)) +
                  ' NOT_REACHED=' + ','.join(sorted(phases - reached)))


if __name__ == '__main__':
    unittest.main()
