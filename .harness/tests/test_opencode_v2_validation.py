"""Mutation checks for source gates, not native runtime-behavior proof."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest import mock

import check_runtime_dependencies as dependencies
import validate


class NativeAdapterSourceGateTests(unittest.TestCase):
    def test_native_entrypoint_contract_is_checked_separately_from_engine(self):
        validate.validate_continuity_contract()
        target = validate.ROOT / ".opencode/plugins/awoki-continuity/index.ts"
        original_read = Path.read_text
        source = original_read(target)
        for marker in (
            "export default Plugin.define", 'id: "awoki.continuity"',
            'ctx.tool.hook("execute.before"', 'ctx.tool.hook("execute.after"',
            'ctx.session.hook("context"', 'ctx.session.hook("compaction"',
            'ctx.event.subscribe({signal: controller.signal})',
            'event.data.item.type === "user"', 'event.status !== "completed"',
            'ctx.session.synthetic', 'delivery: "queue", resume: true',
            'controller.abort()', 'engine.dispose()',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, source)
                def read_text(path, *args, **kwargs):
                    return source.replace(marker, "REMOVED_NATIVE_CONTRACT") if path == target else original_read(path, *args, **kwargs)
                with mock.patch.object(Path, "read_text", read_text):
                    with self.assertRaisesRegex(AssertionError, "native V2 adapter"):
                        validate.validate_continuity_contract()
    def test_password_names_remain_excluded_from_compose_and_runtime_snapshot(self):
        compose = validate.ROOT / "docker-compose.opencode.yml"
        snapshot = validate.ROOT / ".harness/bin/awoki-runtime-snapshot"
        original_read = Path.read_text
        validate.validate_compose_shape(compose, ["qdrant", "awoki-opencode-ssh"])
        validate.validate_continuity_contract()
        for key in ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD", "AWOKI_OPENCODE_WEB_PASSWORD"):
            with self.subTest(key=key, boundary="compose"):
                value = original_read(compose).replace("    environment:\n", f"    environment:\n      {key}: fixture-not-a-real-secret\n")
                self.assertNotEqual(value, original_read(compose))
                def read_compose(path, *args, **kwargs):
                    return value if path == compose else original_read(path, *args, **kwargs)
                with mock.patch.object(Path, "read_text", read_compose):
                    with self.assertRaisesRegex(AssertionError, "password must not be stored in Compose"):
                        validate.validate_compose_shape(compose, ["qdrant", "awoki-opencode-ssh"])
            with self.subTest(key=key, boundary="snapshot"):
                def read_snapshot(path, *args, **kwargs):
                    text = original_read(path, *args, **kwargs)
                    return text + f"\nexport {key}=fixture-not-a-real-secret\n" if path == snapshot else text
                with mock.patch.object(Path, "read_text", read_snapshot):
                    with self.assertRaisesRegex(AssertionError, "never persist the Web password"):
                        validate.validate_continuity_contract()


class DependencySourceGateTests(unittest.TestCase):
    def assert_dependency_rejected(self, relative, mutate, message):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dependencies.main(), 0)
        target = dependencies.ROOT / relative
        original_read = Path.read_text
        changed = mutate(original_read(target))
        self.assertNotEqual(changed, original_read(target))
        def read_text(path, *args, **kwargs):
            return changed if path == target else original_read(path, *args, **kwargs)
        stderr = io.StringIO()
        with mock.patch.object(Path, "read_text", read_text), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as error:
                dependencies.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn(message, stderr.getvalue())

    def test_source_latest_and_native_definition_policy_remain_fail_closed(self):
        for package in ("@opencode/plugin", "@opencode/client"):
            with self.subTest(package=package):
                def pin_package(text):
                    data = json.loads(text)
                    data["dependencies"][package] = "2.4.1"
                    return json.dumps(data)
                self.assert_dependency_rejected(".opencode/package.json", pin_package, "must follow latest")
        for marker in ('import { Plugin } from "@opencode/plugin"', "export default Plugin.define", 'id: "awoki.continuity"'):
            with self.subTest(marker=marker):
                self.assert_dependency_rejected(".opencode/plugins/awoki-continuity/index.ts", lambda text: text.replace(
                    marker, "REMOVED_NATIVE_DEFINITION"), "native V2 definition")
        for name, field, wrong in (
            ("opencode_cli", "default_channel", "safe"),
            ("opencode_plugin_api", "install_policy", "latest"),
            ("opencode_sdk_api", "install_policy", "latest"),
        ):
            with self.subTest(name=name):
                def change_policy(text):
                    data = json.loads(text)
                    data["critical_runtime"][name][field] = wrong
                    return json.dumps(data)
                self.assert_dependency_rejected(".harness/runtime-dependencies.lock.json", change_policy,
                    "must remain latest" if name == "opencode_cli" else "must match the resolved CLI version")

    def test_image_materializes_both_apis_at_the_exact_resolved_cli(self):
        for package in ("@opencode/plugin", "@opencode/client"):
            with self.subTest(package=package):
                self.assert_dependency_rejected("Dockerfile.opencode", lambda text: text.replace(
                    package + "@${resolved_opencode}", package + "@latest"), "dynamic OpenCode compatibility marker")


if __name__ == "__main__":
    unittest.main()
