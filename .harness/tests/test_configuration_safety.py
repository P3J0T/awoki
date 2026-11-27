from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import evidence_store
import jsonc
import rag_backend
import reference_catalog
import validate

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".harness/bin/awoki-ai-configure"


class ConfigurationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="awoki-config-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env_path = self.root / ".env"
        self.config_path = self.root / ".opencode-state/config/opencode.jsonc"
        self.ns = runpy.run_path(str(SCRIPT))
        self.globals = self.ns["main"].__globals__

    def invoke(self, *args, environment=None, stdin=""):
        output = io.StringIO()
        env = {"AWOKI_ROOT": str(self.root), **(environment or {})}
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", [str(SCRIPT), "--non-interactive", *args]), patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(output):
            self.assertEqual(self.ns["main"](), 0)
        return output.getvalue()

    def initialize(self, *args):
        self.invoke("--base-url", "https://old.example/v1", *args, environment={"AWOKI_AI_API_KEY": "synthetic-secret"})

    def values(self):
        return self.ns["_read_env"](self.env_path)[1]

    def config(self):
        return json.loads(self.config_path.read_text())

    def test_key_rotation_is_key_only_and_preserves_disabled_reranker(self):
        self.initialize("--no-reranker")
        before_env, before_config = self.env_path.read_text(), self.config_path.read_bytes()
        output = self.invoke("--key-only", "--api-key-stdin", stdin="Bearer rotated-synthetic\n", environment={"AWOKI_AI_BASE_URL": "https://unexpected.example/v1", "AWOKI_AI_AUTH_MODE": "invalid"})
        self.assertEqual(self.env_path.read_text(), before_env.replace("synthetic-secret", "rotated-synthetic"))
        self.assertEqual(self.config_path.read_bytes(), before_config)
        self.assertEqual(self.values()["AWOKI_RERANK_ENABLED"], "0")
        self.assertNotIn("rotated-synthetic", output)

    def test_compiler_preserves_operator_jsonc_and_timeout_settings(self):
        self.initialize()
        config = self.config()
        config["provider"]["custom-openai"]["options"]["timeout"] = 123456
        config["provider"]["custom-openai"]["options"]["chunkTimeout"] = 23456
        text = json.dumps(config, indent=2).replace(
            '"models": {', '// model policy stays here\n      "models": {'
        )
        operator = '  // operator policy: untouched, including spacing\n  "watcher" : { "ignore" : ["private/**",], },\n'
        text = text.replace('{\n', '{\n' + operator, 1)
        self.config_path.write_text(text)
        self.invoke("--context", "200000")
        actual_text = self.config_path.read_text()
        self.assertIn(operator, actual_text)
        self.assertIn('// model policy stays here', actual_text)
        config = jsonc.loads(actual_text)
        options = config["provider"]["custom-openai"]["options"]
        self.assertEqual(options["timeout"], 123456)
        self.assertEqual(options["chunkTimeout"], 23456)
        self.invoke("--add-chat-model", "--chat-model", "second")
        self.assertIn(operator, self.config_path.read_text())
        self.assertIn('// model policy stays here', self.config_path.read_text())

    def test_add_model_preserves_all_retrieval_and_provider_options(self):
        self.initialize("--no-reranker")
        before, provider = self.values(), self.config()["provider"]["custom-openai"]
        self.invoke("--add-chat-model", "--chat-model", "second", "--context", "32000", "--output", "4000", environment={"AWOKI_AI_BASE_URL": "invalid", "AWOKI_AI_AUTH_MODE": "invalid"})
        after = self.values()
        for key, value in before.items():
            if key not in {"AWOKI_OPENCODE_MODEL", "AWOKI_OPENCODE_MODEL_NAME", "AWOKI_OPENCODE_CONTEXT", "AWOKI_OPENCODE_OUTPUT"}:
                self.assertEqual(after[key], value, key)
        actual = self.config()["provider"]["custom-openai"]
        self.assertEqual(actual["options"], provider["options"])
        self.assertEqual(actual["models"]["qwen3.8-27b"], provider["models"]["qwen3.8-27b"])
        self.assertEqual(actual["models"]["second"]["limit"], {"context": 32000, "output": 4000})

    def test_native_v2_provider_stays_native_through_update_rotation_add_and_rename(self):
        self.initialize("--no-reranker", "--auth-mode", "header", "--auth-header", "authorization")
        config = self.config()
        provider = config.pop("provider")["custom-openai"]
        provider["package"] = "aisdk:" + provider.pop("npm")
        provider["settings"] = provider.pop("options")
        provider["headers"] = provider["settings"].pop("headers")
        provider["settings"]["timeout"] = 321000
        provider["body"] = {"parallel_tool_calls": False}
        provider["models"]["qwen3.8-27b"]["variants"] = [{"id": "quiet", "body": {"temperature": 0.2}}]
        config["providers"] = {"custom-openai": provider, "unrelated": {"models": {"other": {}}}}
        config["model"] = "custom-openai/qwen3.8-27b#quiet"
        config["agents"] = {"title": {"model": "custom-openai/qwen3.8-27b"}}
        config["commands"] = {"review": {"template": "review", "model": "custom-openai/qwen3.8-27b#quiet"}}
        self.config_path.write_text('// native operator configuration\n' + json.dumps(config, indent=2).replace('"variants":', '// operator variant policy\n          "variants":'))
        before_values = self.values()
        self.invoke("--context", "200000")
        actual = jsonc.loads(self.config_path.read_text())
        self.assertNotIn("provider", actual, "native provider must not be shadowed by a legacy duplicate")
        native = actual["providers"]["custom-openai"]
        self.assertEqual(native["package"], "aisdk:@ai-sdk/openai-compatible")
        self.assertNotIn("options", native)
        self.assertNotIn("npm", native)
        self.assertEqual(native["settings"]["timeout"], 321000)
        self.assertNotIn("apiKey", native["settings"])
        self.assertEqual(native["headers"]["Authorization"], "{env:AWOKI_EMBEDDING_API_KEY}")
        self.assertEqual(native["body"], provider["body"])
        self.assertEqual(native["models"]["qwen3.8-27b"]["variants"], provider["models"]["qwen3.8-27b"]["variants"])
        before_rotation = self.config_path.read_bytes()
        self.invoke("--key-only", "--api-key-stdin", stdin="rotated-synthetic\n")
        self.assertEqual(self.config_path.read_bytes(), before_rotation)
        self.invoke("--add-chat-model", "--chat-model", "second", "--context", "64000", "--output", "4000")
        self.invoke("--provider-id", "renamed")
        actual = jsonc.loads(self.config_path.read_text())
        self.assertEqual(set(actual["providers"]), {"renamed", "unrelated"})
        self.assertEqual(set(actual["providers"]["renamed"]["models"]), {"qwen3.8-27b", "second"})
        self.assertEqual(actual["model"], "renamed/qwen3.8-27b#quiet")
        self.assertEqual(actual["agents"]["title"]["model"], "renamed/qwen3.8-27b")
        self.assertEqual(actual["commands"]["review"]["model"], "renamed/qwen3.8-27b#quiet")
        for key in ("AWOKI_EMBEDDING_MODEL", "AWOKI_EMBEDDING_DEPLOYMENT_ID", "AWOKI_VECTOR_SIZE", "AWOKI_RERANK_ENABLED"):
            self.assertEqual(self.values()[key], before_values[key], key)
        self.assertIn('// native operator configuration', self.config_path.read_text())
        self.assertIn('// operator variant policy', self.config_path.read_text())

    def test_provider_rename_preserves_exact_same_document_policy_and_comments(self):
        self.initialize("--no-reranker")
        baseline = self.config()
        baseline_env = self.env_path.read_bytes()
        for experimental in (False, True):
            for effect in ("allow", "deny"):
                with self.subTest(experimental=experimental, effect=effect):
                    self.env_path.write_bytes(baseline_env)
                    config = json.loads(json.dumps(baseline))
                    policies = [
                        {"action": "provider.use", "resource": "*", "effect": "deny"},
                        {"action": "provider.use", "resource": "custom-openai", "effect": effect},
                        {"action": "provider.use", "resource": "custom-openai-extra", "effect": "allow"},
                        {"action": "provider.use", "resource": "unrelated-*", "effect": "deny"},
                        {"action": "provider.use", "resource": "*a*", "effect": "allow"},
                        {"action": "tool.use", "resource": "custom-openai", "effect": "deny"},
                        {"action": "tool.use", "resource": "custom-*", "effect": "deny"},
                    ]
                    owner = config.setdefault("experimental", {}) if experimental else config
                    owner["policies"] = policies
                    text = json.dumps(config, indent=2).replace('"resource":', '// rule comment retained\n        "resource":')
                    self.config_path.write_text('// operator policy retained\n' + text)
                    self.ns["validate_provider_config"](jsonc.loads(self.config_path.read_text()))
                    # Valid compiler baseline first; exactly one rename follows.
                    self.invoke()
                    self.assertEqual(jsonc.loads(self.config_path.read_text()), config)
                    before_env = self.env_path.read_bytes()
                    self.invoke("--provider-id", "renamed")
                    actual_text = self.config_path.read_text()
                    actual = jsonc.loads(actual_text)
                    expected = json.loads(json.dumps(config))
                    expected_owner = expected["experimental"] if experimental else expected
                    expected_owner["policies"][1]["resource"] = "renamed"
                    expected["provider"]["renamed"] = expected["provider"].pop("custom-openai")
                    self.assertEqual(actual, expected)
                    self.assertEqual(actual_text.count('// rule comment retained'), text.count('// rule comment retained'))
                    self.assertIn('// operator policy retained', actual_text)
                    self.assertEqual(self.env_path.read_bytes(), before_env.replace(b'custom-openai', b'renamed'))
                    # Restore only owned fixture baseline for the next case.
                    self.env_path.write_bytes(before_env)

    def test_ambiguous_wildcard_rename_refuses_before_documents_or_reload(self):
        message = "provider rename changes wildcard availability policy; update it explicitly before renaming"
        for native in (False, True):
            for source in ("policies", "experimental", "enabled_providers", "disabled_providers"):
                for pattern in ("custom-*", "custom-opena?", "renam*"):
                    with self.subTest(native=native, source=source, pattern=pattern):
                        self.env_path.unlink(missing_ok=True)
                        self.config_path.parent.mkdir(parents=True, exist_ok=True)
                        self.config_path.write_text('{"providers":{}}' if native else '{}')
                        self.initialize("--no-reranker")
                        config = jsonc.loads(self.config_path.read_text())
                        if source in ("policies", "experimental"):
                            owner = config.setdefault("experimental", {}) if source == "experimental" else config
                            owner["policies"] = [{"action": "provider.use", "resource": pattern, "effect": "deny"}]
                        else:
                            config[source] = [pattern, "custom-openai-extra"]
                        self.config_path.write_text('// wildcard operator intent\n' + json.dumps(config, indent=2))
                        # The policy itself is valid; updating without renaming works.
                        self.invoke()
                        before = self.env_path.read_bytes(), self.config_path.read_bytes()
                        with patch.dict(self.globals, {"_reload": Mock(), "_apply_configuration": Mock()}):
                            with self.assertRaisesRegex(ValueError, "^" + message + "$"):
                                self.invoke("--provider-id", "renamed", "--reload")
                            self.globals["_apply_configuration"].assert_not_called()
                            self.globals["_reload"].assert_not_called()
                        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_native_timeout_contract_rejects_single_mutations_without_writes_or_reload(self):
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text('{"providers":{}}')
        self.initialize("--no-reranker")
        checker = ROOT / ".harness/bin/opencode-user-config-check"

        def check():
            return subprocess.run([str(checker), str(self.config_path)], env={**os.environ, "AWOKI_ROOT": str(self.root)}, capture_output=True, text=True, timeout=10)

        for field in ("timeout", "headerTimeout", "chunkTimeout"):
            for valid in (False, 0, -1, 1.5, 321000):
                with self.subTest(field=field, valid=valid):
                    config = jsonc.loads(self.config_path.read_text())
                    config["providers"]["custom-openai"]["settings"][field] = valid
                    self.config_path.write_text(json.dumps(config))
                    self.invoke("--context", "200000")
                    self.assertEqual(check().returncode, 0)
                    saved = jsonc.loads(self.config_path.read_text())["providers"]["custom-openai"]["settings"][field]
                    self.assertEqual(saved, valid)
                    self.assertIs(type(saved), type(valid))
            baseline = self.config_path.read_bytes()
            for invalid in ("bad-timeout", True, None, [], {}, float("nan"), float("inf"), -float("inf")):
                with self.subTest(field=field, invalid=invalid):
                    config = jsonc.loads(baseline.decode())
                    config["providers"]["custom-openai"]["settings"][field] = invalid
                    self.config_path.write_text(json.dumps(config))
                    before = self.env_path.read_bytes(), self.config_path.read_bytes()
                    message = f"native provider settings.{field} must be a finite number or false"
                    with patch.dict(self.globals, {"_reload": Mock()}) as _:
                        with self.assertRaisesRegex(ValueError, "^" + message.replace(".", r"\.") + "$"):
                            self.invoke("--context", "200000", "--reload")
                        self.globals["_reload"].assert_not_called()
                    result = check()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stderr, f"[awoki] invalid OpenCode user JSONC {self.config_path}: {message}\n")
                    self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)
            self.config_path.write_bytes(baseline)

    def test_endpoint_change_rederives_linked_reranker_and_embedding_identity(self):
        self.initialize()
        self.invoke("--base-url", "https://new.example/v1", "--embedding-model", "new-embedding")
        values = self.values()
        self.assertEqual(values["AWOKI_RERANK_URL"], "https://new.example/rerank")
        self.assertEqual(values["AWOKI_EMBEDDING_DEPLOYMENT_ID"], "new-embedding")

    def test_fresh_installer_env_uses_custom_http_reranker_not_native_tei(self):
        self.env_path.write_text((ROOT / ".env.example").read_text())
        self.initialize("--enable-reranker")
        self.assertEqual(self.values()["AWOKI_RERANK_PROVIDER"], "http")
        self.assertEqual(self.values()["AWOKI_RERANK_MODEL"], "bge-reranker")

    def test_existing_native_tei_format_is_preserved_by_configuration_and_rotation(self):
        self.initialize("--rerank-provider", "tei")
        self.invoke("--key-only", "--api-key-stdin", stdin="new-synthetic\n")
        self.assertEqual(self.values()["AWOKI_RERANK_PROVIDER"], "tei")
        self.invoke("--context", "200000")
        self.assertEqual(self.values()["AWOKI_RERANK_PROVIDER"], "tei")

    def test_interactive_changes_refresh_linked_defaults_and_accept_raw_authorization(self):
        self.initialize()

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        def answer(prompt):
            for prefix, value in (
                ("Custom provider base URL", "https://interactive.example/v1"),
                ("Embedding model ID", "interactive-embedding"),
                ("Authentication mode", "header"),
                ("Custom API-key header name", "authorization"),
            ):
                if prompt.startswith(prefix):
                    return value
            return ""

        with patch.dict(os.environ, {"AWOKI_ROOT": str(self.root)}, clear=True), patch("sys.argv", [str(SCRIPT)]), patch("sys.stdin", Terminal()), redirect_stdout(Terminal()), patch("builtins.input", side_effect=answer), patch("getpass.getpass", return_value=""):
            self.assertEqual(self.ns["main"](), 0)
        values = self.values()
        self.assertEqual(values["AWOKI_RERANK_URL"], "https://interactive.example/rerank")
        self.assertEqual(values["AWOKI_EMBEDDING_DEPLOYMENT_ID"], "interactive-embedding")
        self.assertEqual(values["AWOKI_AI_AUTH_HEADER"], "Authorization")

    def test_explicit_separate_reranker_is_preserved(self):
        self.initialize("--rerank-url", "https://separate.example/rank")
        self.invoke("--base-url", "https://new.example/v1")
        self.assertEqual(self.values()["AWOKI_RERANK_URL"], "https://separate.example/rank")

    def test_provider_rename_preserves_models_and_default_references(self):
        self.initialize()
        self.invoke("--add-chat-model", "--chat-model", "second")
        config = self.config()
        config["model"] = "custom-openai/second"
        config["agent"] = {"build": {"model": "custom-openai/qwen3.8-27b"}}
        self.config_path.write_text(json.dumps(config))
        self.invoke("--provider-id", "renamed")
        actual = self.config()
        self.assertEqual(set(actual["provider"]), {"renamed"})
        self.assertEqual(set(actual["provider"]["renamed"]["models"]), {"qwen3.8-27b", "second"})
        self.assertEqual(actual["model"], "renamed/second")
        self.assertEqual(actual["agent"]["build"]["model"], "renamed/qwen3.8-27b")

    def test_auth_switch_deduplicates_case_insensitively(self):
        self.initialize()
        config = self.config()
        config["provider"]["custom-openai"]["options"]["headers"]["authorization"] = "old-header"
        self.config_path.write_text(json.dumps(config))
        self.invoke("--auth-mode", "header", "--auth-header", "X-API-Key")
        headers = self.config()["provider"]["custom-openai"]["options"]["headers"]
        self.assertEqual({key.lower() for key in headers}, {"x-api-key", "user-agent"})
        self.invoke("--auth-mode", "header", "--auth-header", "authorization")
        self.assertEqual(self.values()["AWOKI_AI_AUTH_HEADER"], "Authorization")

    def test_second_replace_failure_restores_both_documents(self):
        self.initialize()
        before = (self.env_path.read_bytes(), self.config_path.read_bytes())
        replace = os.replace
        failed = False

        def fail_once(source, target):
            nonlocal failed
            if Path(target) == self.config_path and not failed:
                failed = True
                raise OSError("injected write failure")
            return replace(source, target)

        with patch.object(os, "replace", side_effect=fail_once), self.assertRaisesRegex(ValueError, "previous files restored"):
            self.invoke("--base-url", "https://new.example/v1")
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_native_v2_reload_failure_restores_commented_files_byte_exactly(self):
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text('{ // existing native config\n"providers": {},\n"permissions": [{"action":"shell","resource":"*","effect":"ask"}],\n}\n')
        self.initialize("--no-reranker")
        before = (self.env_path.read_bytes(), self.config_path.read_bytes())
        with patch.dict(self.globals, {"_reload": Mock(side_effect=[RuntimeError("failed"), None])}):
            with self.assertRaisesRegex(ValueError, "previous files restored"):
                self.invoke("--base-url", "https://new.example/v1", "--reload")
            self.assertEqual(self.globals["_reload"].call_count, 2)
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)
        self.assertEqual(self.values()["AWOKI_RERANK_ENABLED"], "0")
        with self.assertRaisesRegex(ValueError, "output limit"):
            self.invoke("--add-chat-model", "--chat-model", "bad", "--context", "100", "--output", "101")
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_dual_format_managed_provider_conflict_fails_without_writes(self):
        self.initialize()
        config = self.config()
        config["providers"] = {"custom-openai": {"models": {"operator": {}}}}
        self.config_path.write_text(json.dumps(config))
        before = (self.env_path.read_bytes(), self.config_path.read_bytes())
        with self.assertRaisesRegex(ValueError, "both V1 and V2"):
            self.invoke("--context", "200000")
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_jsonc_surgical_edits_handle_comments_commas_strings_and_deletions(self):
        for text in ('{"one":1,/*retain*/"two":{"url":"https://example.test/,}"},}',
                     '{"one":1,//retain\n"two":{"url":"https://example.test/,}"}}',
                     '{/*retain*/"two":{"url":"https://example.test/,}"},"one":1}'):
            for after in ({"two": {"url": "https://example.test/,}"}},
                          {"one": 2, "two": {"url": "https://example.test/,}"}, "new": {}},
                          {"replacement": {}}):
                with self.subTest(text=text, after=after):
                    self.config_path.parent.mkdir(parents=True, exist_ok=True)
                    self.config_path.write_text(text)
                    actual = self.ns["_config_text"](self.config_path, after)
                    self.assertEqual(jsonc.loads(actual), after)
                    self.assertIn("retain", actual)

    def test_reload_failure_rolls_back_files_and_attempts_previous_runtime(self):
        self.initialize()
        before = (self.env_path.read_bytes(), self.config_path.read_bytes())
        with patch.dict(self.globals, {"_reload": Mock(side_effect=[RuntimeError("failed"), None])}):
            reload = self.globals["_reload"]
            with self.assertRaisesRegex(ValueError, "previous files restored"):
                self.invoke("--base-url", "https://new.example/v1", "--reload")
            self.assertEqual(reload.call_count, 2)
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_dry_run_writes_nothing_and_does_not_disclose_key(self):
        output = self.invoke("--dry-run", "--reload", environment={"AWOKI_AI_API_KEY": "synthetic-secret"})
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertNotIn("synthetic-secret", output)
        self.assertIn("dry_run", output)

    def test_config_files_are_private_even_when_old_mode_is_444(self):
        self.initialize()
        self.env_path.chmod(0o444)
        self.config_path.chmod(0o444)
        self.invoke("--base-url", "https://new.example/v1")
        self.assertEqual(self.env_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)

    def test_invalid_limits_do_not_modify_files(self):
        self.initialize()
        before = self.env_path.read_bytes(), self.config_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "output limit"):
            self.invoke("--context", "100", "--output", "101")
        self.assertEqual((self.env_path.read_bytes(), self.config_path.read_bytes()), before)

    def test_all_jsonc_readers_agree_and_do_not_join_tokens(self):
        text = '{/* comment */"url":"https://example.test/a,}","items":[1,2,],}'
        expected = {"url": "https://example.test/a,}", "items": [1, 2]}
        for strip in (jsonc.strip_jsonc, validate._strip_jsonc, self.ns["_strip_jsonc"]):
            self.assertEqual(json.loads(strip(text)), expected)
            with self.assertRaises(ValueError):
                json.loads(strip('{"bad":1/* separator */2}'))
            with self.assertRaises(ValueError):
                strip('{/* unclosed')

    def test_installer_calls_shared_compiler_instead_of_legacy_model_prompt(self):
        installer = (ROOT / "install-awoki.sh").read_text()
        self.assertIn('"$ROOT/.harness/bin/awoki-ai-configure"', installer)
        self.assertNotIn('prompt_value "Embedding deployment/model identity"', installer)

    def test_reload_does_not_report_success_when_docker_state_is_unavailable(self):
        harness_bin = self.root / ".harness/bin"
        harness_bin.mkdir(parents=True)
        shutil.copy2(ROOT / ".harness/bin/awoki-compose", harness_bin / "awoki-compose")
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        docker = fake_bin / "docker"
        log = self.root / "docker-calls.log"
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$AWOKI_TEST_DOCKER_LOG"\nexit "${AWOKI_TEST_DOCKER_EXIT:-0}"\n')
        docker.chmod(0o755)
        for docker_exit, success in (("0", True), ("7", False)):
            log.unlink(missing_ok=True)
            completed = subprocess.run(
                ["/usr/bin/make", "-f", str(ROOT / "Makefile"), "-o", "opencode-user-config-check", "opencode-config-reload"],
                cwd=self.root,
                env={"PATH": str(fake_bin) + ":/usr/bin:/bin", "AWOKI_TEST_DOCKER_EXIT": docker_exit,
                     "AWOKI_TEST_DOCKER_LOG": str(log), "AWOKI_NETWORK_MONITOR": "0"},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(completed.returncode == 0, success, completed.stderr)
            self.assertEqual(log.read_text().strip(), "compose -f docker-compose.opencode.yml ps -q awoki-opencode-ssh")
            if not success:
                self.assertIn("cannot query Docker runtime state", completed.stderr)
                self.assertNotIn("next start will load it", completed.stdout)


class EvidenceChronologyTests(unittest.TestCase):
    def test_capture_order_survives_changed_mtimes_and_legacy_ties_are_explicit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kwargs = {"tool": "codebase_search", "scope_identity": {}}
            hit = {"path": "app.go", "start_line": 1, "symbol_name": "Authenticate"}
            with patch.object(evidence_store, "_now", return_value="2026-09-10T12:00:00.000Z"):
                first = evidence_store.put(root, "demo", kind="one", payload={"hits": [hit]}, **kwargs)
                second = evidence_store.put(root, "demo", kind="two", payload={"hits": [hit]}, **kwargs)
            candidate = first["candidate_index"][0]["candidate_id"]
            os.utime(evidence_store._path(root, "demo", first["evidence_ref"]), ns=(2000000000, 2000000000))
            os.utime(evidence_store._path(root, "demo", second["evidence_ref"]), ns=(1000000000, 1000000000))
            found = reference_catalog._candidate_object(root, "demo", candidate)
            self.assertEqual(found["first_materialized_in"], first["evidence_ref"])
            original = evidence_store.metadata

            def legacy(*args):
                meta = original(*args)
                meta.pop("created_at_ns", None)
                return meta

            with patch.object(evidence_store, "metadata", side_effect=legacy):
                found = reference_catalog._candidate_object(root, "demo", candidate)
            self.assertEqual(found["first_materialized_in"], "")
            self.assertTrue(found["first_materialization_ambiguous"])


class ProviderErrorSafetyTests(unittest.TestCase):
    def setUp(self):
        for name in ("_LAST_EMBEDDING_ERROR", "_LAST_RERANK_ERROR"):
            self.addCleanup(setattr, rag_backend, name, getattr(rag_backend, name))

    def test_provider_error_bodies_never_reach_status_fallback_hits_or_raised_error(self):
        secret = "synthetic-echoed-secret"
        environment = {"AWOKI_EMBEDDING_PROVIDER": "openai", "AWOKI_RERANK_ENABLED": "1", "AWOKI_RERANK_PROVIDER": "http", "AWOKI_RERANK_URL": "https://synthetic.invalid/rerank"}
        with patch.dict(os.environ, environment, clear=True), patch.object(rag_backend, "_openai_embed_texts", side_effect=RuntimeError(secret)), patch.object(rag_backend, "_remote_rerank_scores", side_effect=RuntimeError(secret)):
            with self.assertRaises(RuntimeError) as caught:
                rag_backend.embed_texts(["synthetic"])
            self.assertNotIn(secret, str(caught.exception))
            hits = rag_backend.rerank_hits("synthetic", [{"preview": "synthetic"}])
            self.assertNotIn(secret, str(hits))
            self.assertNotIn(secret, str(rag_backend.retrieval_status_snapshot()))

    @unittest.skipUnless(importlib.util.find_spec("openai"), "OpenAI SDK not installed on this host")
    def test_actual_embedding_sdk_has_exactly_one_raw_authorization_header(self):
        import httpx
        import openai
        requests = []

        def transport(request):
            requests.append(request)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}], "model": "synthetic", "usage": {"prompt_tokens": 1, "total_tokens": 1}})

        original = openai.OpenAI
        def client(**kwargs):
            return original(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

        with patch.dict(os.environ, {"AWOKI_EMBEDDING_PROVIDER": "openai", "AWOKI_EMBEDDING_BASE_URL": "https://synthetic.invalid/v1", "AWOKI_EMBEDDING_API_KEY": "synthetic-token", "AWOKI_AI_AUTH_MODE": "header", "AWOKI_AI_AUTH_HEADER": "authorization"}, clear=True), patch.object(openai, "OpenAI", side_effect=client):
            rag_backend.embed_texts(["synthetic"])
        self.assertEqual(requests[0].headers.get_list("authorization"), ["synthetic-token"])


if __name__ == "__main__":
    unittest.main()
