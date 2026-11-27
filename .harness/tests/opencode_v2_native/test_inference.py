"""The synthetic inference endpoint drives real host lifecycle, not model quality."""
import json
from pathlib import Path
import tempfile
import unittest
import urllib.request

import native


class InferenceTransportTests(unittest.TestCase):
    def test_concurrent_fixture_scripts_are_routed_by_prompt_not_global_order(self):
        with native.LocalInference() as fixture:
            fixture.scripts = {'SESSION_A_ONLY': [('harness_status', {})],
                               'SESSION_B_ONLY': [('session_work_status', {})]}
            for marker, expected in [('SESSION_B_ONLY', 'session_work_status'), ('SESSION_A_ONLY', 'harness_status')]:
                body = {'messages': [{'role': 'user', 'content': marker}], 'tools': [
                    {'type': 'function', 'function': {'name': name}} for name in ('harness_status', 'session_work_status')]}
                request = urllib.request.Request(fixture.url + '/v1/chat/completions',
                    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(request, timeout=3) as response:
                    content = json.load(response)
                message = content['choices'][0]['message']
                self.assertIn('tool_calls', message, 'session-specific script was not consumed')
                self.assertEqual(message['tool_calls'][0]['function']['name'], expected)
            self.assertTrue(all(not steps for steps in fixture.scripts.values()))

    def test_real_host_consumes_local_sse_and_persists_assistant_message(self):
        self.assertTrue(hasattr(native, 'LocalInference'), 'local SSE inference fixture is not implemented')
        with tempfile.TemporaryDirectory(prefix='e2e-inference-', dir=native.SCRATCH) as tmp:
            base = Path(tmp)
            env = native.clean_env(base)
            with native.LocalInference() as fixture:
                (base / 'opencode.json').write_text(json.dumps(native.model_config(fixture.url)))
                with (base / 'server.log').open('w+') as log:
                    with native.Server(native.DEFAULT_CLI, base, env, log) as server:
                        session = server.ok('POST', '/api/session', {'location': {'directory': str(base)}})['data']
                        sid = session['id']
                        server.ok('POST', f'/api/session/{sid}/prompt', {'text': 'LOCAL_FIXTURE_TRANSPORT'})
                        server.ok('POST', f'/api/experimental/session/{sid}/wait', timeout=45)
                        messages = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
                        self.assertFalse(fixture.errors, fixture.errors)
                        self.assertGreater(len(fixture.requests), 0, 'host never reached local inference; errors=' + json.dumps([m.get('error') for m in messages if m.get('error')]))
                        assistants = [m for m in messages if m['type'] == 'assistant']
                        self.assertTrue(assistants, 'real host persisted no assistant message')
                        self.assertIn('LOCAL_FIXTURE_OK', json.dumps(assistants))
                        self.assertFalse(any(m.get('error') for m in assistants), 'real assistant error')
                        print('SYNTHETIC_INFERENCE real-host assistant persisted; quality NOT TESTED')


    def test_native_todo_compaction_and_restart_keep_real_session(self):
        with native.IsolatedAwoki() as runtime, native.LocalInference() as fixture:
            runtime.configure(fixture.url)
            with runtime.server() as server:
                sid = server.ok('POST', '/api/session', {'location': {'directory': str(runtime.root)}})['data']['id']
                fixture.steps.append(('todowrite', {'todos': [{'content': 'LOCAL_FIXTURE_TODO', 'status': 'pending'}]}))
                native.prompt_wait(server, sid, 'LOCAL_FIXTURE_FIRST_USER')
                self.assertFalse(fixture.errors, fixture.errors)
                todos = native.tool_results(server, sid)
                self.assertEqual(len(todos), 1)
                self.assertEqual(todos[0]['status'], 'completed', native.safe_tool_error(todos[0]))
                server.ok('POST', f'/api/session/{sid}/compact', {})
                server.ok('POST', f'/api/experimental/session/{sid}/wait', timeout=45)
                messages = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
                compactions = [m for m in messages if m['type'] == 'compaction']
                self.assertEqual(len(compactions), 1)
                self.assertEqual(compactions[0]['status'], 'completed', {k: compactions[0].get(k) for k in ('status', 'error')})
                self.assertIn('LOCAL_FIXTURE_OK', compactions[0]['summary'])
            with runtime.server() as server:
                info = server.ok('GET', f'/api/session/{sid}')['data']
                self.assertEqual(info['id'], sid)
                latest = native.prompt_wait(server, sid, 'LOCAL_FIXTURE_NEWEST_USER')
                messages = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
                users = [m for m in messages if m['type'] == 'user']
                self.assertEqual(len(users), 2)
                self.assertIn('LOCAL_FIXTURE_NEWEST_USER', json.dumps(fixture.requests[-1]['messages']))
                self.assertFalse(fixture.errors, fixture.errors)
                print('NATIVE_LIFECYCLE todowrite completed; real compaction summary; same session after restart; newest user in inference request')


if __name__ == '__main__':
    unittest.main()
