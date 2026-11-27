"""Credential-free, loopback-only real OpenCode integration support."""
from __future__ import annotations

import base64
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request


def model_config(url: str) -> dict:
    return {
        'update': 'disable', 'share': 'disabled', 'automations': False,
        'snapshots': False, 'warming': False, 'compaction': {'auto': False, 'background': False},
        'model': 'local-fixture/fixture', 'experimental': {'todo': True},
        'providers': {'local-fixture': {
            'name': 'Synthetic local inference (not model quality)',
            'package': '@opencode/ai/providers/openai-compatible',
            'settings': {'baseURL': url + '/v1', 'apiKey': 'local-fixture-not-a-credential'},
            'models': {'fixture': {'name': 'Local fixture', 'limit': {'context': 32000, 'output': 4096},
                                   'capabilities': {'tools': True}}},
        }},
    }


class LocalInference:
    """Synthetic OpenAI-compatible wire data only. Host events are never injected.

    A caller can queue explicit tool responses. Requests remain in memory only;
    neither messages nor HTTP headers are logged. Unexpected routes fail closed.
    """
    def __init__(self, steps=()):
        self.steps = list(steps)
        self.scripts: dict[str, list] = {}
        self.requests: list[dict] = []
        self.errors: list[str] = []
        self.tool_names: set[str] = set()
        self.calls: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def __enter__(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                try:
                    if self.path != '/v1/chat/completions':
                        raise ValueError('unexpected inference route: ' + self.path)
                    length = int(self.headers.get('Content-Length', '0'))
                    if length > 2_000_000:
                        raise ValueError('oversized inference request')
                    body = json.loads(self.rfile.read(length))
                    with fixture.lock:
                        fixture.requests.append(body)
                        names = [t['function']['name'] for t in body.get('tools', [])]
                        fixture.tool_names.update(names)
                        # Background title/summary requests have no tools and must
                        # not consume foreground scripted tool calls.
                        markers = [marker for marker in fixture.scripts if marker in json.dumps(body.get('messages', []))]
                        if len(markers) > 1:
                            raise ValueError('ambiguous session-specific inference script')
                        script = fixture.scripts[markers[0]] if markers else fixture.steps
                        step = script.pop(0) if names and script else None
                    if step:
                        suffix, arguments = step
                        matches = [n for n in names if n == suffix or n.endswith('_' + suffix)
                                   or n.endswith('.' + suffix)]
                        if len(matches) != 1:
                            raise ValueError(f'expected one advertised {suffix}; matches={matches}')
                        name = matches[0]
                        with fixture.lock:
                            fixture.calls.append((name, arguments))
                            call_id = 'call_local_' + str(len(fixture.calls))
                        delta = {'role': 'assistant', 'tool_calls': [{
                            'index': 0, 'id': call_id, 'type': 'function',
                            'function': {'name': name, 'arguments': json.dumps(arguments)},
                        }]}
                        finish = 'tool_calls'
                    else:
                        is_compaction = 'You MUST use this format for your response' in json.dumps(body)
                        text = ('## Objective\n- LOCAL_FIXTURE_OK\n\n## Requirements\n- Local fixture only.\n\n## Decisions\n- (none)\n\n## Work State\n### Completed\n- Fixture transport.\n\n### Active\n- (none)\n\n### Blocked\n- (none)\n\n## Next Move\n1. Follow newest user.\n\n## Relevant Files\n- (none)\n\n## Important Context\n- Synthetic inference; no model-quality claim.' if is_compaction else 'LOCAL_FIXTURE_OK')
                        delta, finish = {'role': 'assistant', 'content': text}, 'stop'
                    if body.get('stream'):
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        for content, reason in ((delta, None), ({}, finish)):
                            chunk = {'id': 'chatcmpl-local-fixture', 'object': 'chat.completion.chunk',
                                     'created': 1, 'model': 'fixture',
                                     'choices': [{'index': 0, 'delta': content, 'finish_reason': reason}]}
                            self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
                        self.wfile.write(b'data: [DONE]\n\n')
                        self.wfile.flush()
                        self.close_connection = True
                    else:
                        data = json.dumps({'id': 'chatcmpl-local-fixture', 'object': 'chat.completion',
                            'created': 1, 'model': 'fixture', 'choices': [{'index': 0, 'message': delta,
                            'finish_reason': finish}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                            'total_tokens': 2}}).encode()
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                except Exception as error:
                    fixture.errors.append(str(error))
                    self.send_error(500, 'local fixture protocol failure')

        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http.daemon_threads = True
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.http.server_port}'
        return self

    def __exit__(self, *exc):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)


SCRATCH = Path(tempfile.gettempdir())
DEFAULT_CLI = Path(shutil.which('opencode') or 'opencode')
DEFAULT_PYTHON = Path(sys.executable)


SUBJECT_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_PATH: Path | None = None
EVIDENCE_DIR = Path(__file__).resolve().parent / 'evidence'
DEPENDENCY_ROOT = Path(os.environ.get('AWOKI_PLUGIN_NODE_MODULES') or SUBJECT_ROOT / 'node_modules')


class IsolatedAwoki:
    def __enter__(self):
        self.temp = tempfile.TemporaryDirectory(prefix='e2e-awoki-', dir=SCRATCH)
        self.base = Path(self.temp.name)
        self.root = self.base / 'awoki'
        self.root.mkdir()
        shutil.copytree(SUBJECT_ROOT / '.harness', self.root / '.harness',
                        ignore=shutil.ignore_patterns('tests', '__pycache__', 'state', 'memory', 'index', 'artifacts', '*.pyc', '.env', '.env.*', '*.pem', '*.key'))
        skills = SUBJECT_ROOT / '.opencode/skills'
        if skills.is_dir():
            shutil.copytree(skills, self.root / '.opencode/skills')
        self.env = clean_env(self.base)
        self.global_root = self.base / 'global'
        self.env.update({'AWOKI_ROOT': str(self.root), 'HARNESS_ROOT': str(self.root),
                         'AWOKI_GLOBAL_ROOT': str(self.global_root),
                         'AWOKI_DISABLE_AUTO_FTS': '1',
                         'PYTHONPATH': str(self.root / '.harness'),
                         'PYTHON': str(DEFAULT_PYTHON),
                         'AWOKI_PYTHON': str(DEFAULT_PYTHON)})
        self.logs = []
        return self

    def expected_tools(self):
        manifest = json.loads((self.root / '.harness/manifest.json').read_text())
        return {name for group in manifest['tools'].values() if isinstance(group, list) for name in group}

    def configure(self, url, *, plugin=False, codemode=False):
        config = model_config(url)
        # No inherited provider keys, Burp integration, embeddings or user MCP.
        mcp_env = {k: v for k, v in self.env.items() if not k.startswith('OPENCODE_')}
        config['mcp'] = {'servers': {'awoki': {
            'type': 'local', 'protocol': 'legacy', 'codemode': codemode,
            'command': env_command([str(DEFAULT_PYTHON), str(Path(__file__).with_name('mcp_wire.py')),
                                    '--trace', str(self.base / 'mcp-wire.jsonl'), '--',
                                    *env_command([str(DEFAULT_PYTHON), str(self.root / '.harness/server.py')], mcp_env)], mcp_env),
            'timeout': {'startup': 20000, 'catalog': 20000, 'execution': 20000},
        }}}
        config['permissions'] = [
            {'action': '*', 'resource': '*', 'effect': 'deny'},
            {'action': 'awoki_*', 'resource': '*', 'effect': 'allow'},
            {'action': 'todowrite', 'resource': '*', 'effect': 'allow'},
        ]
        if codemode:
            config['permissions'].append({'action': 'execute', 'resource': '*', 'effect': 'allow'})
        if plugin:
            source = PLUGIN_PATH or SUBJECT_ROOT / '.opencode/plugins/awoki-continuity'
            if not source.exists():
                raise AssertionError('Awoki plugin candidate not found; supply --plugin PATH')
            # Source must execute against a disposable installation, never the checkout.
            relative = source.resolve().relative_to(SUBJECT_ROOT.resolve())
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns('node_modules', '__pycache__'))
            else:
                shutil.copy2(source, target)
            dependencies = DEPENDENCY_ROOT
            if not dependencies.is_dir():
                raise AssertionError('plugin dependencies not found; supply --node-modules NODE_MODULES')
            (self.root / 'node_modules').symlink_to(dependencies, target_is_directory=True)
            config['plugins'] = [str(target)]
        (self.root / 'opencode.json').write_text(json.dumps(config))

    @contextlib.contextmanager
    def server(self):
        log_path = self.base / f'server-{len(self.logs)}.log'
        self.logs.append(log_path)
        with log_path.open('w+') as output:
            with Server(DEFAULT_CLI, self.root, self.env, output) as server:
                yield server

    def __exit__(self, *exc):
        try:
            trace = self.base / 'mcp-wire.jsonl'
            if trace.exists():
                EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
                (EVIDENCE_DIR / ('e2e-' + self.base.name + '-mcp-wire.log')).write_text(trace.read_text())
        finally:
            self.temp.cleanup()


def prompt_wait(server: Server, sid: str, text: str):
    admitted = server.ok('POST', f'/api/session/{sid}/prompt', {'text': text})['data']
    server.ok('POST', f'/api/experimental/session/{sid}/wait', timeout=60)
    messages = server.ok('GET', f'/api/session/{sid}/message?limit=200')['data']
    errors = [m['error'] for m in messages if m.get('error')]
    if errors:
        raise AssertionError('real host assistant error: ' + json.dumps(errors))
    return admitted


def tool_results(server: Server, sid: str):
    messages = server.ok('GET', f'/api/session/{sid}/message?limit=200&order=asc')['data']
    result = []
    for message in messages:
        for part in message.get('content', []):
            if part.get('type') != 'tool':
                continue
            state = part['state']
            content = state.get('content', [])
            text = '\n'.join(item.get('text', '') for item in content if item.get('type') == 'text')
            try:
                output = json.loads(text)
            except json.JSONDecodeError:
                output = text
            result.append({'tool': part['name'], 'status': state['status'],
                           'id': part['id'], 'message_id': message['id'],
                           'metadata': state.get('metadata', {}),
                           'input': state.get('input', {}), 'output': output,
                           'error': state.get('error')})
    return result


def assert_compaction_transition(before, after, messages_before, messages_after):
    old = {m['id'] for m in messages_before if m.get('type') == 'compaction' and m.get('status') == 'completed'}
    new = {m['id'] for m in messages_after if m.get('type') == 'compaction' and m.get('status') == 'completed'}
    if not new - old:
        raise AssertionError('no new completed host compaction observed')
    if after.get('compaction_generation', 0) <= before.get('compaction_generation', 0):
        raise AssertionError('Awoki compaction witness did not advance from pre-compaction state')
    for field in ('last_user_message_id', 'user_turn_generation'):
        if before.get(field) is None or after.get(field) != before[field]:
            raise AssertionError(f'compaction changed or lacked durable human admission: {field}')


def safe_tool_error(result):
    return json.dumps({k: result.get(k) for k in ('tool', 'status', 'error')})


def clean_env(base: Path) -> dict[str, str]:
    (base / 'tmp').mkdir(parents=True, exist_ok=True)
    env = {'PATH': str(DEFAULT_PYTHON.parent) + ':/usr/local/bin:/usr/bin:/bin', 'HOME': str(base / 'home'),
           'LANG': 'C.UTF-8', 'TMPDIR': str(base / 'tmp'), 'NO_COLOR': '1',
           'OPENCODE_DISABLE_AUTOUPDATE': '1', 'OPENCODE_DISABLE_MODELS_FETCH': '1',
           'OPENCODE_DISABLE_CLAUDE_CODE': '1', 'OPENCODE_DISABLE_FILEWATCHER': '1',
           'OPENCODE_DISABLE_FFF': '1'}
    # 2.4.1 server-process.ts maps these to Config.Options.project/content.
    # CONTENT overlays, rather than replaces, system config; Server also refuses
    # a present system root before launching (the CLI has no system=false flag).
    env.update({'OPENCODE_CONFIG_PROJECT_DISABLE': '1', 'OPENCODE_CONFIG_CONTENT': '{}'})
    for name in ('CONFIG', 'CACHE', 'DATA', 'STATE'):
        env['XDG_' + name + '_HOME'] = str(base / name.lower())
    for name in ('HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME'):
        Path(env[name]).mkdir(parents=True, exist_ok=True)
    return env


def isolated_config_env(root: Path, env: dict[str, str], *, system_roots=None):
    import sys
    if sys.platform != 'linux':
        raise RuntimeError('isolated native integration requires Linux; system/MDM exclusion is unverified elsewhere')
    roots = [Path('/etc/opencode')] if system_roots is None else system_roots
    for path in roots:
        if os.path.lexists(path):
            raise RuntimeError(f'cannot exclude system configuration: {path}; use a clean Linux sandbox')
    result = dict(env)
    result['OPENCODE_CONFIG_PROJECT_DISABLE'] = '1'
    config = root / 'opencode.json'
    result['OPENCODE_CONFIG_CONTENT'] = config.read_text() if config.exists() else '{}'
    json.loads(result['OPENCODE_CONFIG_CONTENT'])
    return result


def redact(value: str, secrets_: list[str] | tuple[str, ...] = ()) -> str:
    for secret in secrets_:
        if secret:
            value = value.replace(secret, '[REDACTED]')
    return re.sub(r'(?i)Basic\s+[A-Za-z0-9+/=_-]+', 'Basic [REDACTED]', value)


def env_command(command: list[str], env: dict[str, str]) -> list[str]:
    return ['/usr/bin/env', '-i', *[f'{key}={value}' for key, value in sorted(env.items())], *command]


class Child:
    """Own a disposable Linux subtree, including detached MCP descendants.

    A dedicated subreaper owns only this invocation. EOF triggers bounded cleanup
    even if the runner dies; no process-name, shared subreaper, or killpg guesses.
    """
    def __init__(self, command: list[str], cwd: Path, env: dict[str, str], output=None):
        self.command, self.cwd, self.env, self.output = command, cwd, env, output
        self.process = None
        self.returncode = None
        self.records = []
        self.buffer = b''

    def _read(self, timeout: float = 0):
        import select
        if self.report is None:
            return False
        if select.select([self.report], [], [], timeout)[0]:
            data = os.read(self.report, 65536)
            self.buffer += data
            while b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                record = json.loads(line)
                self.records.append(record)
                if 'returncode' in record:
                    self.returncode = record['returncode']
            return bool(data)
        return True

    def __enter__(self):
        if sys.platform != 'linux' or not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
            raise RuntimeError('owned child cleanup requires Linux pidfds and subreaper support')
        try:
            # Endpoints remain startup-owned until Popen returns successfully.
            # Either allocation or owner launch may fail before readiness exists.
            with contextlib.ExitStack() as runner_ends, contextlib.ExitStack() as launch_ends:
                report, report_write = os.pipe()
                runner_ends.callback(os.close, report)
                launch_ends.callback(os.close, report_write)
                control_read, control = os.pipe()
                launch_ends.callback(os.close, control_read)
                runner_ends.callback(os.close, control)
                owner = subprocess.Popen(env_command([str(DEFAULT_PYTHON),
                    str(Path(__file__).with_name('owned_process.py')), str(report_write), str(control_read),
                    *self.command], self.env), cwd=self.cwd, env={}, stdin=subprocess.DEVNULL,
                    stdout=self.output or subprocess.DEVNULL, stderr=subprocess.STDOUT,
                    pass_fds=(report_write, control_read), start_new_session=True)
                self.owner, self.report, self.control = owner, report, control
                self.process = self
                runner_ends.pop_all()  # __exit__ now owns EOF-driven cleanup.
            deadline = time.monotonic() + 5
            while not self.records and time.monotonic() < deadline:
                if not self._read(.1):
                    raise RuntimeError('subtree owner failed prerequisites before starting child')
            if not self.records or 'pid' not in self.records[0]:
                raise RuntimeError('subtree owner readiness timed out')
            self.pid = self.records[0]['pid']
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def poll(self):
        self._read()
        return self.returncode

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while self.poll() is None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.command, timeout)
            self._read(.02)
        return self.returncode

    def __exit__(self, *exc):
        if self.process is not None:
            os.close(self.control)
            try:
                # Kernel-uninterruptible children cannot be guaranteed dead. A
                # failed/expired cleanup remains a hard error, never a PASS.
                self.owner.wait(timeout=6)
                while self._read():
                    pass
                if self.owner.returncode or not any(r.get('clean') is True for r in self.records):
                    raise RuntimeError('owned subtree cleanup failed: ' + json.dumps(self.records))
            finally:
                os.close(self.report)
                self.report = None
                self.process = None


def port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, cli: Path, root: Path, env: dict[str, str], output):
        self.cli, self.root, self.env, self.output = cli, root, dict(env), output
        self.password = secrets.token_urlsafe(32)
        self.env['OPENCODE_SERVER_PASSWORD'] = self.password
        self.url = f'http://127.0.0.1:{port()}'
        self.auth = 'Basic ' + base64.b64encode(('opencode:' + self.password).encode()).decode()
        self.child = None

    def request(self, method: str, path: str, body=None, *, authenticated=True, timeout=30) -> tuple[int, Any]:
        headers = {'Accept': 'application/json'}
        if authenticated:
            headers['Authorization'] = self.auth
        if body is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.url + path, method=method, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        try:
            raw = response.read().decode(errors='replace')
            status = response.status
        finally:
            response.close()
        if not isinstance(status, int):
            raise AssertionError('HTTP response did not carry a numeric status')
        raw = redact(raw, [self.password, self.auth])
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw
        return status, data

    def ok(self, method: str, path: str, body=None, **kwargs) -> Any:
        status, data = self.request(method, path, body, **kwargs)
        if status not in (200, 201, 202, 204):
            raise AssertionError(f'{method} {path.split("?")[0]}: HTTP {status} {json.dumps(data)}')
        return data

    def __enter__(self):
        self.env = isolated_config_env(self.root, self.env)
        self.child = Child([str(self.cli), 'serve', '--hostname', '127.0.0.1', '--port', self.url.rsplit(':', 1)[1]],
                           self.root, self.env, self.output)
        self.process = self.child.__enter__()
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise AssertionError(f'OpenCode serve exited {self.process.returncode}; inspect sanitized server log')
                try:
                    status, info = self.request('GET', '/api/info', timeout=1)
                    if status == 200:
                        if not isinstance(info, dict) or info.get('version') != '2.4.1' or info.get('pid') != self.process.pid:
                            raise AssertionError('readiness returned wrong host version or process identity')
                        return self
                except (OSError, TimeoutError):
                    pass
                time.sleep(.1)
            raise AssertionError('OpenCode /api/info readiness timed out')
        except BaseException:
            self.child.__exit__(None, None, None)
            self._save_log()
            raise

    def _save_log(self):
        self.output.flush()
        stream = getattr(self.output, 'buffer', self.output)
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - 131072))
        tail = stream.read(131072)
        if isinstance(tail, bytes):
            tail = tail.decode('utf-8', errors='replace')
        raw = ('[TRUNCATED: retained last 128 KiB]\n' if size > 131072 else '') + tail
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        path = EVIDENCE_DIR / f'e2e-server-{self.process.pid}-{secrets.token_hex(4)}.log'
        path.write_text(redact(raw, [self.password, self.auth]))

    def __exit__(self, *exc):
        if self.child:
            try:
                self.child.__exit__(*exc)
            finally:
                self._save_log()
