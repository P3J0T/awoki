"""Awoki engine over the real V2 MCP adapter; no port plugin required here."""
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode

import native


class McpTransportTests(unittest.TestCase):
    def test_real_codemode_safe_call_and_nested_failure_outcomes(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url, codemode=True)
            with runtime.server() as server:
                sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                code = 'return await tools.awoki.harness_status(' + json.dumps({'session_id': sid}) + ');'
                fixture.steps.extend([('execute', {'code': code}),
                    ('execute', {'code': 'return await tools.awoki.harness_status({session_id: 7});'})])
                native.prompt_wait(server, sid, 'LOCAL_FIXTURE_REAL_CODEMODE')
                self.assertFalse(fixture.errors, fixture.errors)
                self.assertFalse(fixture.steps, 'Code Mode scripts not exhausted')
                results = native.tool_results(server, sid)
                self.assertEqual(len(results), 2, [native.safe_tool_error(r) for r in results])
                self.assertTrue(all(r['tool'] == 'execute' for r in results))
                self.assertEqual(results[0]['status'], 'completed', native.safe_tool_error(results[0]))
                self.assertEqual(results[0]['metadata']['toolCalls'][0]['status'], 'completed')
                self.assertEqual(results[1]['metadata']['toolCalls'][0]['status'], 'error')
                self.assertTrue(results[1]['metadata']['error'], 'nested schema failure was reported successful')
                calls = [json.loads(line) for line in (runtime.base / 'mcp-wire.jsonl').read_text().splitlines()
                         if json.loads(line)['method'] == 'tools/call']
                self.assertEqual(len(calls), 1, 'invalid nested input must never reach MCP')
                self.assertEqual(calls[0]['session_id'], sid)
                print('CODEMODE_TRANSPORT real execute -> nested MCP status; invalid input failed before MCP')

    def test_catalog_121_and_real_safe_project_memory_calls(self):
        self.assertTrue(hasattr(native, 'IsolatedAwoki'), 'isolated Awoki runtime fixture is not implemented')
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url)
            with runtime.server() as server:
                query = '?' + urlencode({'directory': str(runtime.root)})
                import time
                deadline = time.monotonic() + 25
                while True:
                    servers = server.ok('GET', '/api/mcp' + query)['data']
                    if any(s['name'] == 'awoki' and s['status']['status'] not in ('pending',) for s in servers) or time.monotonic() > deadline:
                        break
                    time.sleep(.1)
                self.assertTrue(any(s['name'] == 'awoki' and s['status']['status'] == 'connected' for s in servers), servers)
                sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                token = 'fixture-scope-token'
                fixture.steps.extend([
                    ('harness_status', {'session_id': sid}),
                    ('project_open', {'name': 'e2e-only-alpha', 'create_if_missing': True, 'session_id': sid}),
                    ('project_capture', {'summary': token, 'session_id': sid}),
                    ('project_search', {'query': token, 'session_id': sid}),
                    ('project_open', {'name': 'e2e-only-beta', 'create_if_missing': True, 'session_id': sid}),
                    ('project_search', {'query': token, 'session_id': sid}),
                ])
                native.prompt_wait(server, sid, 'LOCAL_FIXTURE_MCP_SAFE_CALLS')
                self.assertFalse(fixture.errors, fixture.errors)
                self.assertFalse(fixture.steps, 'scripted tool calls not exhausted')
                expected = runtime.expected_tools()
                self.assertEqual(len(expected), 121, 'baseline manifest tool contract changed')
                exposed = {name.removeprefix('awoki_') for name in fixture.tool_names if name.startswith('awoki_')}
                self.assertEqual(exposed, expected, {'missing': sorted(expected-exposed), 'extra': sorted(exposed-expected)})
                results = native.tool_results(server, sid)
                self.assertEqual(len(results), 6, [r.get('tool') for r in results])
                for result in results:
                    self.assertEqual(result['status'], 'completed', native.safe_tool_error(result))
                    self.assertNotIn('"error":', json.dumps(result.get('output', '')), native.safe_tool_error(result))
                searches = [r for r in results if r['tool'].endswith('project_search')]
                self.assertIn(token, json.dumps(searches[0]['output']['project_hits']))
                self.assertEqual(searches[1]['output']['project_hits'], [], 'project memory leaked across projects')
                self.assertEqual(searches[1]['output']['global_hits'], [])
                self.assertFalse(any(runtime.global_root.rglob('*.jsonl')) and token in ''.join(p.read_text() for p in runtime.global_root.rglob('*.jsonl')))
                trace = runtime.base / 'mcp-wire.jsonl'
                self.assertTrue(trace.is_file(), 'transparent real-MCP request metadata trace is not implemented')
                wire = [json.loads(line) for line in trace.read_text().splitlines()]
                calls = [item for item in wire if item['method'] == 'tools/call']
                self.assertEqual(len(calls), 6, 'wire trace must record every actual safe tool request')
                self.assertTrue(all(item.get('session_id') == sid for item in calls))
                print('MCP_CATALOG count=121 exact manifest parity; six real MCP calls; project scope isolated')


if __name__ == '__main__':
    unittest.main()
