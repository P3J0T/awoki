"""Real CLI/server smoke: intentionally separate from Awoki port acceptance."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import urlencode

from native import DEFAULT_CLI, SCRATCH, Server, clean_env, env_command

HERE = Path(__file__).resolve().parent


class TransportTests(unittest.TestCase):
    def test_parent_config_cannot_add_config_plugins_or_mcp(self):
        with tempfile.TemporaryDirectory(prefix='e2e-parent-', dir=SCRATCH) as tmp:
            base = Path(tmp)
            root = base / 'nested'
            root.mkdir()
            sentinel = 'PARENT_CONFIG_MUST_NOT_LOAD'
            (base / 'opencode.json').write_text(json.dumps({
                'username': sentinel,
                'plugins': [str(HERE / 'fixtures/observer')],
                'mcp': {'servers': {'parent_sentinel': {'type': 'local', 'protocol': 'legacy',
                    'command': ['/usr/bin/false']}}},
            }))
            (root / 'opencode.json').write_text(json.dumps({'username': 'isolated-child',
                'update': 'disable', 'share': 'disabled', 'automations': False}))
            with (base / 'server.log').open('w+') as log:
                with Server(DEFAULT_CLI, root, clean_env(base), log) as server:
                    query = '?' + urlencode({'directory': str(root)})
                    config = server.ok('GET', '/api/config' + query)
                    self.assertNotIn(sentinel, json.dumps(config), 'ancestor config entered host sources')
                    self.assertIn('isolated-child', json.dumps(config))
                    self.assertEqual(server.ok('GET', '/api/plugin' + query)['data'], [])
                    self.assertEqual(server.ok('GET', '/api/mcp' + query)['data'], [])

    def test_real_cli_auth_config_and_v2_fixture_plugin(self):
        with tempfile.TemporaryDirectory(prefix='e2e-transport-', dir=SCRATCH) as tmp:
            base = Path(tmp)
            root = base / 'workspace'
            root.mkdir()
            env = clean_env(base)
            result = subprocess.run(env_command([str(DEFAULT_CLI), '--version'], env),
                                    env={}, cwd=root, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.decode().strip(), 'opencode v2.4.1')
            fixture = HERE / 'fixtures' / 'observer'
            self.assertTrue((fixture / 'index.js').is_file(), 'known V2 fixture plugin is not implemented')
            (root / 'opencode.json').write_text(json.dumps({
                'update': 'disable', 'share': 'disabled', 'automations': False,
                'plugins': [str(fixture)], 'username': 'awoki-native-e2e',
            }))
            with (base / 'server.log').open('w+') as log:
                with Server(DEFAULT_CLI, root, env, log) as server:
                    info = server.ok('GET', '/api/info')
                    self.assertEqual(info['version'], '2.4.1')
                    self.assertEqual(info['pid'], server.process.pid)
                    self.assertIn('capabilities', info)
                    for path in ('/api/info', '/api/config', '/api/plugin', '/api/session', '/api/mcp'):
                        status, body = server.request('GET', path, authenticated=False)
                        self.assertEqual(status, 401, (path, body))
                        self.assertEqual(body['_tag'], 'UnauthorizedError', body)
                        print('DENIAL', path, status, json.dumps(body))
                    query = '?' + urlencode({'directory': str(root)})
                    config = server.ok('GET', '/api/config' + query)
                    documents = [c['info'] for c in config if c['type'] == 'document']
                    self.assertTrue(any(c.get('username') == 'awoki-native-e2e' for c in documents), config)
                    import time
                    deadline = time.monotonic() + 20
                    while True:
                        plugins = server.ok('GET', '/api/plugin' + query)['data']
                        observed = [p for p in plugins if p.get('id') == 'awoki-e2e-observer']
                        if observed or time.monotonic() > deadline:
                            break
                        time.sleep(.1)
                    self.assertEqual(len(observed), 1, plugins)
                    self.assertEqual(observed[0]['state']['status'], 'active', observed)


if __name__ == '__main__':
    unittest.main()
