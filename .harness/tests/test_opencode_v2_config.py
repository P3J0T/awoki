"""OpenCode 2 configuration contracts; synthetic fixtures, never operator state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import jsonc
import provider_contract_probe

ROOT = Path(__file__).resolve().parents[2]


class V2FixtureIsolationTests(unittest.TestCase):
    def test_system_configuration_presence_refuses_to_launch(self):
        with tempfile.TemporaryDirectory(prefix="awoki-v2-isolation-") as temporary:
            root = Path(temporary)
            path = root / "opencode.jsonc"
            path.write_text("{}")
            with patch.object(provider_contract_probe.sys, "platform", "linux"), patch.object(provider_contract_probe.os.path, "lexists", return_value=True), patch.object(provider_contract_probe.subprocess, "Popen") as spawn:
                spawn.return_value.poll.return_value = None
                with patch("httpx.Client"), self.assertRaisesRegex(RuntimeError, "system configuration cannot be excluded"):
                    with provider_contract_probe.OpenCodeFixture("unused", root, path):
                        pass
                spawn.assert_not_called()

    def test_fixture_passes_explicit_content_and_disables_project_discovery(self):
        with tempfile.TemporaryDirectory(prefix="awoki-v2-isolation-") as temporary:
            root = Path(temporary)
            path = root / "opencode.jsonc"
            path.write_text('{"experimental":{"todo":true}}')
            with patch.object(provider_contract_probe.os.path, "lexists", return_value=False), patch.object(provider_contract_probe.subprocess, "Popen") as spawn, patch("httpx.Client"):
                spawn.return_value.poll.return_value = None
                with provider_contract_probe.OpenCodeFixture("unused", root, path):
                    env = spawn.call_args.kwargs["env"]
                    self.assertEqual(env.get("OPENCODE_CONFIG_CONTENT"), path.read_text())
                    self.assertEqual(env.get("OPENCODE_CONFIG_PROJECT_DISABLE"), "1")
                    self.assertNotEqual(env["HOME"], os.environ["HOME"])


class V2ProjectConfigurationTests(unittest.TestCase):
    def test_project_defaults_keep_todos_budget_and_conservative_permissions(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            with self.subTest(filename=filename):
                config = jsonc.loads((ROOT / filename).read_text())
                self.assertTrue(config.get("experimental", {}).get("todo"), "V2 todos require explicit enablement")
                self.assertEqual(config["compaction"], {
                    "auto": True, "keep": {"tokens": 15000}, "buffer": 10000,
                })
                rules = config["permissions"]
                for action in ("edit", "shell", "external_directory", "awoki_cross_project_code_search"):
                    self.assertIn({"action": action, "resource": "*", "effect": "ask"}, rules)
                self.assertNotIn("permission", config)
                self.assertFalse(any(rule["action"] in {"*", "execute", "awoki_*"} for rule in rules))
                # Supported V1 MCP syntax intentionally remains: no inversion or
                # endpoint/header change is needed merely to load it in V2.
                burp = config["mcp"]["burp"]
                self.assertIs(burp["enabled"], True)
                self.assertIs(burp["oauth"], False)
                self.assertEqual(burp["timeout"], 30000)
                self.assertEqual(burp["headers"], {"Host": "127.0.0.1:9876", "Origin": "http://127.0.0.1:9876"})
                self.assertEqual(config["mcp"]["awoki"]["timeout"], 120000)


class V2ProviderValidationTests(unittest.TestCase):
    def test_reload_gate_rejects_timeout_mutation_after_valid_baseline(self):
        checker = ROOT / ".harness/bin/opencode-user-config-check"
        with tempfile.TemporaryDirectory(prefix="awoki-v2-timeout-") as temporary:
            path = Path(temporary) / "opencode.jsonc"
            config: dict = {"providers": {"test": {"settings": {"timeout": 10000}}}}

            def check():
                return subprocess.run([str(checker), str(path)], env={**os.environ, "AWOKI_ROOT": temporary}, capture_output=True, text=True, timeout=10)

            path.write_text(json.dumps(config))
            self.assertEqual(check().returncode, 0)
            config["providers"]["test"]["settings"]["timeout"] = "bad-timeout"
            path.write_text(json.dumps(config))
            before = path.read_bytes()
            result = check()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr, f"[awoki] invalid OpenCode user JSONC {path}: native provider settings.timeout must be a finite number or false\n")
            self.assertEqual(path.read_bytes(), before)

    def test_user_check_rejects_malformed_native_provider_fields(self):
        checker = ROOT / ".harness/bin/opencode-user-config-check"
        invalid = [
            {"providers": []},
            {"providers": {"test": {"settings": []}}},
            {"providers": {"test": {"headers": {"Authorization": "one", "authorization": "two"}}}},
            {"providers": {"test": {"models": {"chat": {"limit": {"context": 100, "output": 101}}}}}},
            {"providers": {"test": {"options": {"headers": {"Authorization": "ignored"}}}}},
            {"providers": {"test": {"npm": "@ai-sdk/openai-compatible"}}},
        ]
        with tempfile.TemporaryDirectory(prefix="awoki-v2-check-") as temporary:
            path = Path(temporary) / "opencode.jsonc"
            for config in invalid:
                with self.subTest(config=config):
                    path.write_text(json.dumps(config))
                    completed = subprocess.run([str(checker), str(path)], env={**os.environ, "AWOKI_ROOT": temporary}, capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(completed.returncode, 0, "native configuration must not bypass the safety check")
                    self.assertNotIn("ignored", completed.stderr)
            path.write_text(json.dumps({"providers": {"test": {"package": "aisdk:@ai-sdk/openai-compatible", "headers": {"X-API-Key": "{env:SYNTHETIC_KEY}"}, "settings": {"timeout": 10000}, "models": {"chat": {"limit": {"context": 1000, "output": 100}}}}}}))
            completed = subprocess.run([str(checker), str(path)], env={**os.environ, "AWOKI_ROOT": temporary}, capture_output=True, text=True, timeout=10)
            self.assertEqual(completed.returncode, 0, completed.stderr)


@unittest.skipUnless(os.environ.get("AWOKI_TEST_OPENCODE_BIN"), "set AWOKI_TEST_OPENCODE_BIN to the official V2 binary for isolated loopback integration")
class V2RealConfigurationTests(unittest.TestCase):
    def test_real_fixture_excludes_owned_ancestor_configuration(self):
        with tempfile.TemporaryDirectory(prefix="awoki-v2-ancestor-") as temporary:
            ancestor = Path(temporary)
            sentinel = ancestor / "opencode.jsonc"
            sentinel.write_text(json.dumps({"commands": {"ancestor_sentinel": {"template": "must not load"}}}))
            with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], ancestor, sentinel) as host:
                entries = host.get("/api/config")
                info = next(entry["info"] for entry in entries if entry.get("path") == str(sentinel))
                self.assertIn("ancestor_sentinel", info["commands"])
            root = ancestor / "child"
            root.mkdir()
            path = root / "opencode.jsonc"
            path.write_text('{"experimental":{"todo":true}}')
            with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path) as host:
                entries = host.get("/api/config")
                self.assertFalse(any(entry.get("path") == str(sentinel) for entry in entries), entries)
                for entry in entries:
                    self.assertNotIn("ancestor_sentinel", entry.get("info", {}).get("commands", {}))
                self.assertTrue(next(entry["info"] for entry in entries if entry.get("path") == str(path))["experimental"]["todo"])

    def test_real_v2_provider_rename_rewrites_object_selections_only_for_matching_provider(self):
        compiler = ROOT / ".harness/bin/awoki-ai-configure"
        with tempfile.TemporaryDirectory(prefix="awoki-v2-rename-") as temporary:
            root = Path(temporary)
            path = root / ".opencode-state/config/opencode.jsonc"
            path.parent.mkdir(parents=True)
            path.write_text('{"providers":{}}')
            environment = {**os.environ, "AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-rename-only"}

            def compile_profile(*args):
                result = subprocess.run([str(compiler), "--non-interactive", *args], cwd=root, env=environment, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

            compile_profile("--base-url", "http://127.0.0.1:1/v1", "--no-reranker")
            config = jsonc.loads(path.read_text())
            provider = config["providers"]["custom-openai"]
            provider["settings"]["timeout"] = False
            provider["body"] = {"temperature": 0.2}
            provider["models"]["qwen3.8-27b"]["variants"] = [{"id": "quiet", "body": {"temperature": 0.1}}]
            selection = {"providerID": "custom-openai", "model": "qwen3.8-27b", "variant": "quiet"}
            unrelated = {"providerID": "custom-openai-extra", "model": "other", "variant": "untouched"}
            config["model"] = dict(selection)
            config["agents"] = {"title": {"model": dict(selection)}, "unrelated": {"model": unrelated}}
            config["commands"] = {"review": {"template": "review", "model": dict(selection)}, "unrelated": {"template": "other", "model": unrelated}}
            text = json.dumps(config, indent=2).replace('"providerID":', '// selection comment retained\n    "providerID":')
            path.write_text('// operator policy retained\n' + text)

            def assert_host(expected_id):
                with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path, {"AWOKI_EMBEDDING_API_KEY": "synthetic-rename-only"}) as host:
                    entries = host.get("/api/config")
                    info = next(entry["info"] for entry in entries if entry.get("path") == str(path))
                    expected = {**selection, "providerID": expected_id}
                    self.assertEqual(info["model"], expected)
                    self.assertEqual(info["agents"]["title"]["model"], expected)
                    self.assertEqual(info["commands"]["review"]["model"], expected)
                    self.assertIn(expected_id, info["providers"])
                    self.assertIs(info["providers"][expected_id]["settings"]["timeout"], False)

            assert_host("custom-openai")  # Positive baseline before the single rename.
            compile_profile("--provider-id", "renamed")
            actual_text = path.read_text()
            actual = jsonc.loads(actual_text)
            expected = {**selection, "providerID": "renamed"}
            self.assertEqual(actual["model"], expected)
            self.assertEqual(actual["agents"]["title"]["model"], expected)
            self.assertEqual(actual["commands"]["review"]["model"], expected)
            self.assertEqual(actual["agents"]["unrelated"]["model"], unrelated)
            self.assertEqual(actual["commands"]["unrelated"]["model"], unrelated)
            self.assertEqual(actual["providers"], {"renamed": provider})
            self.assertEqual(actual_text.count('// selection comment retained'), text.count('// selection comment retained'))
            self.assertIn('// operator policy retained', actual_text)
            assert_host("renamed")

    def test_real_v2_provider_rename_preserves_media_selections_and_variants(self):
        compiler = ROOT / ".harness/bin/awoki-ai-configure"
        cases = (
            ({"providerID": "custom-openai", "model": "render", "variant": "quiet"},
             {"providerID": "custom-openai", "model": "clip", "variant": "quiet"}),
            ("custom-openai/render#quiet", "custom-openai/clip#quiet"),
            ("custom-openai/render#quiet", "custom-openai-extra/clip#quiet"),
            ({"providerID": "custom-openai-extra", "model": "render", "variant": "quiet"},
             {"providerID": "custom-openai", "model": "clip", "variant": "quiet"}),
            (False, True), (True, False),
        )
        for image, video in cases:
            with self.subTest(image=image, video=video), tempfile.TemporaryDirectory(prefix="awoki-v2-media-") as temporary:
                root = Path(temporary)
                path = root / ".opencode-state/config/opencode.jsonc"
                path.parent.mkdir(parents=True)
                path.write_text('{"providers":{}}')
                environment = {**os.environ, "AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-media-only"}

                def compile_profile(*args):
                    result = subprocess.run([str(compiler), "--non-interactive", *args], cwd=root, env=environment, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)

                compile_profile("--base-url", "http://127.0.0.1:1/v1", "--no-reranker")
                config = jsonc.loads(path.read_text())
                provider = config["providers"]["custom-openai"]
                provider["settings"]["unrelated"] = {"providerID": "custom-openai", "model": "not-a-selection"}
                for model, kind in (("render", "image"), ("clip", "video")):
                    provider["models"][model] = {"type": kind, "variants": [{"id": "quiet", "body": {"quality": "low"}}]}
                config["providers"]["custom-openai-extra"] = json.loads(json.dumps(provider))
                config["experimental"] = {
                    "image_generate": {"model": image} if not isinstance(image, bool) else image,
                    "video_generate": {"model": video} if not isinstance(video, bool) else video,
                    "todo": True,
                }
                text = json.dumps(config, indent=2).replace('"model":', '// media comment retained\n        "model":')
                path.write_text('// media operator configuration\n' + text)

                def expected(value, provider_id, normalized=False):
                    if isinstance(value, bool):
                        return value
                    if isinstance(value, str):
                        old, suffix = value.split("/", 1)
                        selected = provider_id if old == "custom-openai" else old
                        if not normalized:
                            return {"model": selected + "/" + suffix}
                        model, variant = suffix.split("#")
                        return {"model": {"providerID": selected, "model": model, "variant": variant}}
                    return {"model": {**value, "providerID": provider_id if value["providerID"] == "custom-openai" else value["providerID"]}}

                def assert_host(provider_id):
                    with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path, {"AWOKI_EMBEDDING_API_KEY": "synthetic-media-only"}) as host:
                        info = next(entry["info"] for entry in host.get("/api/config") if entry.get("path") == str(path))
                        for field, value in (("image_generate", image), ("video_generate", video)):
                            self.assertEqual(info["experimental"][field], expected(value, provider_id, True))
                        deadline = time.monotonic() + 15
                        models = {}
                        while time.monotonic() < deadline:
                            models = {row["id"]: row for row in host.get("/api/model?types=image&types=video")["data"] if row["providerID"] == provider_id}
                            if {"render", "clip"} <= models.keys():
                                break
                            time.sleep(0.05)
                        self.assertTrue({"render", "clip"} <= models.keys())
                        for model, kind in (("render", "image"), ("clip", "video")):
                            self.assertEqual(models[model]["type"], kind)
                            self.assertEqual(models[model]["variants"], provider["models"][model]["variants"])
                        print(json.dumps({"contract": "CFG-R1", "provider": provider_id, "normalized": info["experimental"], "media_models": {key: {"type": value["type"], "variants": value["variants"]} for key, value in models.items()}}, sort_keys=True))

                assert_host("custom-openai")  # Valid native baseline, then one rename.
                compile_profile("--provider-id", "renamed")
                actual_text = path.read_text()
                actual = jsonc.loads(actual_text)
                self.assertEqual(actual["experimental"], {
                    "image_generate": expected(image, "renamed"),
                    "video_generate": expected(video, "renamed"), "todo": True,
                })
                self.assertEqual(actual["providers"], {"renamed": provider, "custom-openai-extra": config["providers"]["custom-openai-extra"]})
                self.assertEqual(actual_text.count('// media comment retained'), text.count('// media comment retained'))
                self.assertIn('// media operator configuration', actual_text)
                assert_host("renamed")

    def test_real_v2_rename_preserves_effective_provider_availability(self):
        compiler = ROOT / ".harness/bin/awoki-ai-configure"
        old = "custom-openai"
        prefix = "custom-openai-extra"
        blocked = "policy-blocked"

        def rule(resource, effect):
            return {"action": "provider.use", "resource": resource, "effect": effect}

        cases = (
            ("native-deny", {"policies": [rule(old, "deny"), rule(blocked, "deny")]}, False),
            ("native-allow", {"policies": [rule("*", "deny"), rule(old, "allow"), rule(prefix, "allow")]}, True),
            ("experimental-deny", {"experimental": {"policies": [rule(old, "deny"), rule(blocked, "deny")]}}, False),
            ("experimental-allow", {"experimental": {"policies": [rule("*", "deny"), rule(old, "allow"), rule(prefix, "allow")]}}, True),
            ("merged-precedence", {"experimental": {"policies": [rule(old, "allow")]}, "policies": [rule(old, "deny"), rule(blocked, "deny")]}, False),
            ("legacy-enabled", {"enabled_providers": [old, prefix]}, True),
            ("legacy-disabled", {"disabled_providers": [old, blocked]}, False),
            ("legacy-combined", {"enabled_providers": [old, prefix, blocked], "disabled_providers": [blocked]}, True),
        )
        for native in (False, True):
            for name, availability, allowed in cases:
                with self.subTest(native=native, policy=name), tempfile.TemporaryDirectory(prefix="awoki-v2-policy-") as temporary:
                    root = Path(temporary)
                    path = root / ".opencode-state/config/opencode.jsonc"
                    path.parent.mkdir(parents=True)
                    path.write_text('{"providers":{}}' if native else '{}')
                    environment = {**os.environ, "AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-policy-only"}

                    def compile_profile(*args):
                        result = subprocess.run([str(compiler), "--non-interactive", *args], cwd=root, env=environment, capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode, 0, result.stderr)

                    compile_profile("--base-url", "http://127.0.0.1:1/v1", "--no-reranker")
                    config = jsonc.loads(path.read_text())
                    map_key = "providers" if native else "provider"
                    provider = config[map_key][old]
                    for identifier in (prefix, blocked):
                        config[map_key][identifier] = json.loads(json.dumps(provider))
                    config.update(json.loads(json.dumps(availability)))
                    config.setdefault("experimental", {})["todo"] = True
                    text = json.dumps(config, indent=2).replace('"resource":', '// availability rule retained\n        "resource":')
                    text = text.replace('"enabled_providers": [', '"enabled_providers": [ /* enabled list retained */')
                    text = text.replace('"disabled_providers": [', '"disabled_providers": [ /* disabled list retained */')
                    path.write_text('// availability operator configuration\n' + text)

                    def assert_host(identifier):
                        with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path, {"AWOKI_EMBEDDING_API_KEY": "synthetic-policy-only"}) as host:
                            info = next(entry["info"] for entry in host.get("/api/config") if entry.get("path") == str(path))
                            policies = info["policies"]
                            self.assertIn(rule(identifier, "allow" if allowed else "deny"), policies)
                            self.assertTrue(info["experimental"]["todo"])
                            expected = {prefix} | ({identifier} if allowed else set())
                            settled = 0
                            actual = set()
                            deadline = time.monotonic() + 15
                            while time.monotonic() < deadline:
                                actual = {row["providerID"] for row in host.get("/api/model")["data"]} & {identifier, old, "renamed", prefix, blocked}
                                settled = settled + 1 if actual == expected else 0
                                if settled == 3:
                                    break
                                time.sleep(0.05)
                            self.assertEqual(actual, expected, (name, policies))
                            self.assertEqual(settled, 3)
                            print(json.dumps({"contract": "CFG-R2", "native": native, "case": name, "provider": identifier, "normalized_policies": policies, "available": sorted(actual)}, sort_keys=True))

                    assert_host(old)  # Effective allow/deny baseline, never just startup.
                    compile_profile("--provider-id", "renamed")
                    actual_text = path.read_text()
                    actual = jsonc.loads(actual_text)
                    expected = json.loads(json.dumps(config))
                    expected[map_key]["renamed"] = expected[map_key].pop(old)
                    for owner in (expected, expected["experimental"]):
                        for policy in owner.get("policies", []):
                            if policy["action"] == "provider.use" and policy["resource"] == old:
                                policy["resource"] = "renamed"
                    for field in ("enabled_providers", "disabled_providers"):
                        if field in expected:
                            expected[field] = ["renamed" if value == old else value for value in expected[field]]
                    self.assertEqual(actual, expected)
                    for comment in ('// availability rule retained', '/* enabled list retained */', '/* disabled list retained */', '// availability operator configuration'):
                        self.assertEqual(actual_text.count(comment), text.count(comment) if comment != '// availability operator configuration' else 1)
                    assert_host("renamed")

    def test_real_v2_wildcard_policy_baseline_then_rename_refusal(self):
        compiler = ROOT / ".harness/bin/awoki-ai-configure"
        message = "[awoki] AI configuration error: provider rename changes wildcard availability policy; update it explicitly before renaming\n"
        for source in ("policies", "experimental", "enabled_providers", "disabled_providers"):
            for pattern in ("custom-*", "renam*"):
                with self.subTest(source=source, pattern=pattern), tempfile.TemporaryDirectory(prefix="awoki-v2-wildcard-") as temporary:
                    root = Path(temporary)
                    path = root / ".opencode-state/config/opencode.jsonc"
                    path.parent.mkdir(parents=True)
                    path.write_text('{"providers":{}}')
                    environment = {**os.environ, "AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-wildcard-only"}

                    def compile_profile(*args):
                        return subprocess.run([str(compiler), "--non-interactive", *args], cwd=root, env=environment, capture_output=True, text=True, timeout=10)

                    result = compile_profile("--base-url", "http://127.0.0.1:1/v1", "--no-reranker")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    config = jsonc.loads(path.read_text())
                    config["providers"]["control"] = json.loads(json.dumps(config["providers"]["custom-openai"]))
                    if source in ("policies", "experimental"):
                        owner = config.setdefault("experimental", {}) if source == "experimental" else config
                        owner["policies"] = [{"action": "provider.use", "resource": pattern, "effect": "deny"}]
                    else:
                        config[source] = [pattern, "control"] if source == "enabled_providers" else [pattern]
                    path.write_text('// ambiguous wildcard intent retained\n' + json.dumps(config, indent=2))
                    allowed = (pattern == "custom-*") if source == "enabled_providers" else (pattern == "renam*")

                    def assert_host():
                        with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path, {"AWOKI_EMBEDDING_API_KEY": "synthetic-wildcard-only"}) as host:
                            info = next(entry["info"] for entry in host.get("/api/config") if entry.get("path") == str(path))
                            self.assertIn({"action": "provider.use", "resource": pattern, "effect": "allow" if source == "enabled_providers" else "deny"}, info["policies"])
                            expected = {"control"} | ({"custom-openai"} if allowed else set())
                            settled, actual = 0, set()
                            deadline = time.monotonic() + 15
                            while time.monotonic() < deadline:
                                actual = {row["providerID"] for row in host.get("/api/model")["data"]} & {"control", "custom-openai", "renamed"}
                                settled = settled + 1 if actual == expected else 0
                                if settled == 3:
                                    break
                                time.sleep(0.05)
                            self.assertEqual(actual, expected)
                            self.assertEqual(settled, 3)
                            print(json.dumps({"contract": "CFG-R2-wildcard", "source": source, "pattern": pattern, "normalized_policies": info["policies"], "available": sorted(actual)}, sort_keys=True))

                    assert_host()  # Real effective valid policy before one attempted rename.
                    before = (root / ".env").read_bytes(), path.read_bytes()
                    result = compile_profile("--provider-id", "renamed", "--reload")
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stderr, message)
                    self.assertEqual(((root / ".env").read_bytes(), path.read_bytes()), before)
                    assert_host()  # Refused documents retain the same effective behavior.

    def test_real_v2_preserves_valid_native_timeouts_then_cli_rejects_mutation(self):
        compiler = ROOT / ".harness/bin/awoki-ai-configure"
        checker = ROOT / ".harness/bin/opencode-user-config-check"
        with tempfile.TemporaryDirectory(prefix="awoki-v2-timeout-host-") as temporary:
            root = Path(temporary)
            path = root / ".opencode-state/config/opencode.jsonc"
            path.parent.mkdir(parents=True)
            path.write_text('{"providers":{}}')
            environment = {**os.environ, "AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-timeout-only"}

            def compile_profile(*args):
                return subprocess.run([str(compiler), "--non-interactive", *args], cwd=root, env=environment, capture_output=True, text=True, timeout=10)

            result = compile_profile("--base-url", "http://127.0.0.1:1/v1", "--no-reranker")
            self.assertEqual(result.returncode, 0, result.stderr)
            for valid in (False, 0, -1, 1.5, 321000):
                with self.subTest(valid=valid):
                    config = jsonc.loads(path.read_text())
                    settings = config["providers"]["custom-openai"]["settings"]
                    for field in ("timeout", "headerTimeout", "chunkTimeout"):
                        settings[field] = valid
                    path.write_text(json.dumps(config))
                    result = compile_profile("--context", "200000")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path, {"AWOKI_EMBEDDING_API_KEY": "synthetic-timeout-only"}) as host:
                        entries = host.get("/api/config")
                        info = next(entry["info"] for entry in entries if entry.get("path") == str(path))
                        actual = info["providers"]["custom-openai"]["settings"]
                        for field in ("timeout", "headerTimeout", "chunkTimeout"):
                            self.assertEqual(actual[field], valid)
                            self.assertIs(type(actual[field]), type(valid))
            config = jsonc.loads(path.read_text())
            config["providers"]["custom-openai"]["settings"]["timeout"] = "bad-timeout"
            path.write_text(json.dumps(config))
            before = (root / ".env").read_bytes(), path.read_bytes()
            result = compile_profile("--context", "200000")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, "[awoki] AI configuration error: native provider settings.timeout must be a finite number or false\n")
            result = subprocess.run([str(checker), str(path)], cwd=root, env=environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, f"[awoki] invalid OpenCode user JSONC {path}: native provider settings.timeout must be a finite number or false\n")
            self.assertEqual(((root / ".env").read_bytes(), path.read_bytes()), before)

    def test_real_v2_provider_requests_preserve_each_auth_mode_and_saved_format(self):
        for native in (False, True):
            for mode, header in (("bearer", "Authorization"), ("header", "Authorization"), ("header", "authorization"), ("header", "X-API-Key")):
                with self.subTest(native=native, mode=mode, header=header):
                    results = provider_contract_probe.check_contract(mode, header, opencode_bin=os.environ["AWOKI_TEST_OPENCODE_BIN"], native=native)
                    self.assertEqual(len(results), 3)
                    self.assertEqual(results[-1]["transport"], "opencode-v2-public-api")

    def test_real_v2_normalizes_templates_and_effective_agent_permissions(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            for native_mcp in (False, True):
                with self.subTest(filename=filename, native_mcp=native_mcp), tempfile.TemporaryDirectory(prefix="awoki-v2-config-") as temporary:
                    root = Path(temporary)
                    config = jsonc.loads((ROOT / filename).read_text())
                    config["instructions"] = []
                    # Disable both real integrations before a V2 process sees the
                    # fixture. This tests normalization, never inference/Burp.
                    for server in config["mcp"].values():
                        server["enabled"] = False
                    if native_mcp:
                        for server in config["mcp"].values():
                            server["disabled"] = not server.pop("enabled")
                            timeout = server.pop("timeout")
                            server["timeout"] = {"catalog": timeout, "execution": timeout}
                        config["mcp"] = {"servers": config["mcp"]}
                    path = root / "opencode.jsonc"
                    path.write_text(json.dumps(config))
                    with provider_contract_probe.OpenCodeFixture(os.environ["AWOKI_TEST_OPENCODE_BIN"], root, path) as host:
                        entries = host.get("/api/config")
                        info = next(entry["info"] for entry in entries if entry.get("path") == str(path))
                        self.assertTrue(info["experimental"]["todo"])
                        self.assertEqual(info["compaction"], config["compaction"])
                        servers = info["mcp"]["servers"]
                        for name, timeout in (("burp", 30000), ("awoki", 120000)):
                            self.assertTrue(servers[name]["disabled"])
                            self.assertEqual(servers[name]["timeout"]["catalog"], timeout)
                            self.assertEqual(servers[name]["timeout"]["execution"], timeout)
                        self.assertIs(servers["burp"]["oauth"], False)
                        self.assertEqual(servers["burp"]["headers"], {"Host": "127.0.0.1:9876", "Origin": "http://127.0.0.1:9876"})
                        agent = {"permissions": []}
                        deadline = time.monotonic() + 15
                        while time.monotonic() < deadline:
                            agent = host.get("/api/agent/build")["data"]
                            if all(rule in agent["permissions"] for rule in config["permissions"]):
                                break
                            time.sleep(0.05)
                        for rule in config["permissions"]:
                            self.assertIn(rule, agent["permissions"])


if __name__ == "__main__":
    unittest.main()
