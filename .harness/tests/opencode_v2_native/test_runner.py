"""CLI runner contract: roots/suites can be selected without executing a host."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import unittest

from native import SUBJECT_ROOT, clean_env, env_command, SCRATCH
import tempfile
import run


class RunnerTests(unittest.TestCase):
    def test_node_modules_environment_default_and_empty_fallback(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            base = Path(tmp)
            root = base / 'subject'
            (root / '.harness').mkdir(parents=True)
            (root / '.harness/manifest.json').write_text('{}')
            for value, expected in [(str(base / 'env-deps'), base / 'env-deps'), ('', root / 'node_modules')]:
                with self.subTest(value=value):
                    env = clean_env(base)
                    env['AWOKI_PLUGIN_NODE_MODULES'] = value
                    probe = 'import native,run,sys; run.main(sys.argv[1:]); print("SELECTED_NODE_MODULES="+str(native.DEPENDENCY_ROOT))'
                    result = subprocess.run(env_command([sys.executable, '-c', probe, '--root', str(root),
                        '--cli', sys.executable, '--python', sys.executable, '--scratch-dir', str(base),
                        '--suite', 'support', '--list'], env), env={}, capture_output=True,
                        cwd=Path(__file__).parent, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    self.assertIn('SELECTED_NODE_MODULES=' + str(expected), result.stdout.decode())

    def test_budget_suite_honors_selected_inputs_without_mutating_runner(self):
        # Metadata-only routing fixture: no fake CLI or SDK is executed.
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            base = Path(tmp)
            root = base / 'selected-subject'
            (root / '.harness').mkdir(parents=True)
            (root / '.harness/manifest.json').write_text('{}')
            (root / '.harness/server.py').write_text('# not executed\n')
            candidate = root / 'custom-plugin'
            candidate.mkdir()
            deps = base / 'sdk-only'
            for name in ('plugin', 'client'):
                package = deps / '@opencode' / name / 'package.json'
                package.parent.mkdir(parents=True)
                package.write_text(json.dumps({'version': '2.4.1'}))
            python = base / 'selected-python'
            python.symlink_to(sys.executable)
            evidence = base / 'evidence'
            inputs = ['--root', str(root), '--cli', sys.executable, '--python', str(python),
                      '--scratch-dir', str(base), '--node-modules', str(deps),
                      '--evidence-dir', str(evidence), '--plugin', str(candidate)]
            probe = '''import run, native, sys
run.main(sys.argv[1:] + ['--suite', 'budget', '--list'])
import test_output_limit
before = run.selected_inputs()
case = test_output_limit.OutputLimitNativeTests
case.setUpClass()
assert case.native is not native
assert case.core_root == native.SUBJECT_ROOT
assert case.candidate == native.PLUGIN_PATH
for key in ('DEFAULT_CLI', 'DEFAULT_PYTHON', 'SCRATCH', 'DEPENDENCY_ROOT', 'EVIDENCE_DIR'):
    assert getattr(case.native, key) == getattr(native, key), key
assert run.selected_inputs() == before
print('budget_selected_inputs=ok')
'''
            result = subprocess.run(env_command([sys.executable, '-c', probe, *inputs], clean_env(base)),
                                    cwd=Path(__file__).parent, env={}, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertIn('budget_selected_inputs=ok', result.stdout.decode())

    def test_relocated_runner_uses_only_explicit_roots_and_directory_plugin(self):
        # The copied runner cannot infer the original workspace. No actual global
        # toolchain is renamed, removed, or inspected by this portable fixture.
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            base = Path(tmp)
            root = base / 'relocated'
            here = root / '.harness/tests/opencode_v2_native'
            shutil.copytree(Path(__file__).parent, here, ignore=shutil.ignore_patterns('evidence', '__pycache__'))
            (root / '.harness/manifest.json').write_text(json.dumps({'tools': {}}))
            plugin = root / '.opencode/plugins/awoki-continuity'
            plugin.mkdir(parents=True)
            for name in ('index.ts', 'engine.ts', 'recovery.ts', 'turns.ts'):
                (plugin / name).write_text('// harmless fixture\n')
            deps = base / 'deps'
            deps.mkdir()
            scratch = base / 'scratch'
            scratch.mkdir()
            selected = ['--root', str(root), '--cli', sys.executable, '--python', sys.executable,
                        '--scratch-dir', str(scratch), '--node-modules', str(deps),
                        '--evidence-dir', str(base / 'evidence'), '--plugin', str(plugin)]
            result = subprocess.run(env_command([sys.executable, str(here / 'run.py'), *selected,
                                                 '--suite', 'support', '--list'], clean_env(base)),
                                    env={}, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            forbidden = [str(SUBJECT_ROOT), str(run.native.DEPENDENCY_ROOT)]
            probe = 'FORBIDDEN = ' + repr(forbidden) + '\n' + '''import json, native, run
from pathlib import Path
import os, sys
def forbid_original_paths(event, args):
    if event not in ('open', 'os.listdir', 'os.scandir', 'os.symlink'):
        return
    for arg in args:
        if isinstance(arg, (str, bytes)):
            value = os.fsdecode(arg)
            if os.path.isabs(value) and any(value == root or value.startswith(root + os.sep) for root in FORBIDDEN):
                raise RuntimeError('relocation attempted original unavailable path: ' + value)
sys.addaudithook(forbid_original_paths)
run.main(sys.argv[1:] + ['--suite','support','--list'])
assert run.selected_inputs() == sys.argv[1:], run.selected_inputs()
with native.IsolatedAwoki() as runtime:
    assert runtime.base.is_relative_to(native.SCRATCH)
    runtime.configure('http://127.0.0.1:1', plugin=True)
    copied = runtime.root / '.opencode/plugins/awoki-continuity'
    assert {p.name for p in copied.iterdir()} == {'index.ts','engine.ts','recovery.ts','turns.ts'}
    assert (runtime.root / 'node_modules').readlink() == native.DEPENDENCY_ROOT
'''
            result = subprocess.run(env_command([sys.executable, '-c', probe, *selected], clean_env(base)),
                                    cwd=here, env={}, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_runner_lists_distinct_transport_and_acceptance_suites(self):
        runner = Path(__file__).with_name('run.py')
        self.assertTrue(runner.exists(), 'maintained native integration runner is not implemented')
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            result = subprocess.run(env_command([sys.executable, str(runner), *run.selected_inputs(), '--suite', 'all', '--list'], clean_env(Path(tmp))),
                                    env={}, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn('test_catalog_121_and_real_safe_project_memory_calls', result.stdout.decode())
        self.assertIn('test_plugin_injects_real_session_into_mcp_tool_input', result.stdout.decode())
        self.assertIn('test_configured_cap_on_real_primary_and_compaction_http', result.stdout.decode())
        self.assertIn('test_smaller_model_budget_on_real_primary_and_compaction_http', result.stdout.decode())
        self.assertIn('test_unset_preserves_host_model_budget_on_real_http', result.stdout.decode())


if __name__ == '__main__':
    unittest.main()
