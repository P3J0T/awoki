"""Source-gate checks for the tracked OpenCode V2 permission defaults."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest import mock

import jsonc
import validate


class OpenCodeV2PolicyGateTests(unittest.TestCase):
    def assert_config_rejected(self, filename, mutate, message):
        # Prove the entire baseline reaches the policy gate before one mutation.
        validate.validate_continuity_contract()
        target = validate.ROOT / filename
        original_read = Path.read_text
        config = jsonc.loads(original_read(target))
        mutate(config)

        def read_text(path, *args, **kwargs):
            if path == target:
                return json.dumps(config)
            return original_read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_text):
            with self.assertRaisesRegex(AssertionError, message):
                validate.validate_continuity_contract()

    def test_native_project_policy_passes_the_shared_continuity_gate(self):
        # Exercise the maintained gate, not a second interpretation of config.
        validate.validate_continuity_contract()

    def test_dangerous_native_defaults_require_explicit_ask_rules(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            for action in ("external_directory", "shell", "edit"):
                with self.subTest(filename=filename, action=action):
                    def remove_rule(config):
                        config["permissions"] = [rule for rule in config["permissions"] if rule["action"] != action]
                    self.assert_config_rejected(filename, remove_rule, "explicit V2 permission policy")

    def test_native_todo_cannot_be_disabled_or_left_to_an_ignored_legacy_setting(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            for setting in (False, None):
                with self.subTest(filename=filename, setting=setting):
                    def disable(config):
                        if setting is None:
                            config.pop("experimental", None)
                            config["tools"] = {"todowrite": True}
                        else:
                            config["experimental"]["todo"] = setting
                    self.assert_config_rejected(filename, disable, "enable native V2 TODO")

    def test_native_compaction_cannot_regress_to_ignored_v1_fields(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            for value in (
                {"auto": True, "prune": False, "reserved": 10000},
                {"auto": False, "keep": {"tokens": 15000}, "buffer": 10000},
                {"auto": True, "keep": {"tokens": 15000}, "buffer": 10000, "reserved": 10000},
                {"auto": True, "keep": {"tokens": 15000}},
            ):
                with self.subTest(filename=filename, value=value):
                    self.assert_config_rejected(filename, lambda config: config.update(compaction=value), "native V2 compaction policy")

    def test_later_allow_rules_cannot_shadow_required_approvals(self):
        for filename in ("opencode.jsonc", "opencode.container.jsonc"):
            for action in ("*", "awoki_*", "external_directory"):
                with self.subTest(filename=filename, action=action):
                    def widen(config):
                        config["permissions"].append({"action": action, "resource": "*", "effect": "allow"})
                    self.assert_config_rejected(filename, widen, "explicit V2 permission policy")


if __name__ == "__main__":
    unittest.main()
