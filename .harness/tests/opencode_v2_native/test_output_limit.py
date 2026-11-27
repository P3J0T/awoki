"""Real pinned-host output-budget wire checks; synthetic loopback inference only.

The maintained runner supplies the subject, candidate, CLI, Python, SDK, scratch
and evidence roots through its existing native selections. These native-only
checks belong to --suite budget and --suite all, not top-level unittest discovery.
An isolated helper module keeps temporary composite roots out of other suites.
Missing selected prerequisites fail rather than silently skipping coverage.
"""
from contextlib import ExitStack
from pathlib import Path
import hashlib
import importlib.util
import json
import shutil
import tempfile
from typing import Any
import unittest

import native as selected


class OutputLimitNativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        helpers = Path(selected.__file__).resolve().parent
        if not (helpers / "native.py").is_file() or not (helpers / "owned_process.py").is_file():
            raise AssertionError("maintained native helpers required")
        spec = importlib.util.spec_from_file_location(__name__ + "._native", helpers / "native.py")
        assert spec is not None and spec.loader is not None
        native: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
        cls.core_root = selected.SUBJECT_ROOT
        if not (cls.core_root / ".harness/server.py").is_file():
            raise AssertionError("selected --root must contain the Python core")
        cls.candidate = (selected.PLUGIN_PATH or cls.core_root / ".opencode/plugins/awoki-continuity").resolve()
        if not cls.candidate.is_relative_to(cls.core_root.resolve()) or not cls.candidate.is_dir():
            raise AssertionError("budget candidate must be a directory inside --root")
        native.DEFAULT_PYTHON = selected.DEFAULT_PYTHON.absolute()  # retain venv identity
        native.DEFAULT_CLI = selected.DEFAULT_CLI.absolute()
        native.SCRATCH = selected.SCRATCH
        native.DEPENDENCY_ROOT = selected.DEPENDENCY_ROOT
        native.EVIDENCE_DIR = selected.EVIDENCE_DIR
        if not native.DEFAULT_CLI.is_file():
            raise AssertionError("selected pinned OpenCode CLI is missing")
        versions = [json.loads((native.DEPENDENCY_ROOT / "@opencode" / name / "package.json").read_text())["version"]
                    for name in ("plugin", "client")]
        if versions != ["2.4.1", "2.4.1"]:
            raise AssertionError("matching actual OpenCode 2.4.1 SDKs required")
        cls.native = native

    def assert_wire_budget(self, output: int, expected: int, limit: str | None = "4096"):
        native = self.native
        with ExitStack() as stack:
            composite = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="awoki-output-composite-", dir=native.SCRATCH)))
            # Reuse stable core without modifying it; IsolatedAwoki copies it
            # again before execution. The cap candidate is owned by the composite.
            (composite / ".harness").symlink_to(self.core_root / ".harness", target_is_directory=True)
            native.SUBJECT_ROOT = composite
            native.PLUGIN_PATH = composite / ".opencode/plugins/awoki-continuity"
            shutil.copytree(self.candidate, native.PLUGIN_PATH)
            self.assertTrue(native.PLUGIN_PATH.resolve().is_relative_to(composite.resolve()))
            runtime = stack.enter_context(native.IsolatedAwoki())
            fixture = stack.enter_context(native.LocalInference())
            runtime.configure(fixture.url, plugin=True)
            candidate = self.candidate / "index.ts"
            copied = runtime.root / ".opencode/plugins/awoki-continuity/index.ts"
            self.assertEqual(copied.read_bytes(), candidate.read_bytes(), "must run this checkout's cap plugin")
            config_path = runtime.root / "opencode.json"
            config = json.loads(config_path.read_text())
            config["providers"]["local-fixture"]["models"]["fixture"]["limit"]["output"] = output
            config_path.write_text(json.dumps(config))
            if limit is not None:
                runtime.env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = limit
            else:
                self.assertNotIn("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX", runtime.env)
            with runtime.server() as server:
                sid = server.ok("POST", "/api/session", {"location": {"directory": str(runtime.root)}})["data"]["id"]
                native.prompt_wait(server, sid, "LOCAL_OUTPUT_BUDGET_ONLY")
                self.assertFalse(fixture.errors, fixture.errors)
                primary = [body for body in fixture.requests if body.get("tools")]
                self.assertTrue(primary, "real host must send a primary model HTTP request")
                for body in primary:
                    self.assertEqual(body.get("max_completion_tokens"), expected,
                                     "real primary HTTP output budget must preserve the explicit cap and smaller model limit")
                    self.assertNotIn("max_tokens", body, "pinned local OpenAI-compatible route uses max_completion_tokens")
                before = len(fixture.requests)
                server.ok("POST", f"/api/session/{sid}/compact", {})
                server.ok("POST", f"/api/experimental/session/{sid}/wait", timeout=60)
                messages = server.ok("GET", f"/api/session/{sid}/message?limit=200")["data"]
                compactions = [m for m in messages if m.get("type") == "compaction"]
                self.assertTrue(compactions, "host must persist actual compaction")
                self.assertEqual(compactions[-1]["status"], "completed", "host compaction must complete")
                # Correlate the new HTTP body to pinned compaction instructions,
                # not a coincident late background title request.
                compact = [body for body in fixture.requests[before:]
                           if "You MUST use this format for your response" in json.dumps(body.get("messages", []))]
                self.assertTrue(compact, "real compaction must reach model HTTP")
                for body in compact:
                    # Pinned compaction.ts:851-855 retains context.tools; their
                    # presence is not a primary/compaction discriminator.
                    self.assertEqual(body.get("max_completion_tokens"), expected,
                                     "real compaction HTTP budget must preserve cap and smaller model limit")
                    self.assertNotIn("max_tokens", body)
                self.assertFalse(fixture.errors, fixture.errors)
                witness = {"model_output": output, "configured_cap": limit, "expected": expected,
                           "primary_requests": len(primary), "compaction_requests": len(compact),
                           "candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest()}
            self.assertTrue(any(row.get("clean") is True for row in server.child.records),
                            "owned real-host subtree cleanup must be verified")
            print("OUTPUT_LIMIT_REAL_HTTP " + json.dumps({**witness, "cleanup": "clean"}, sort_keys=True))

    def test_configured_cap_on_real_primary_and_compaction_http(self):
        self.assert_wire_budget(8192, 4096)

    def test_smaller_model_budget_on_real_primary_and_compaction_http(self):
        self.assert_wire_budget(1024, 1024)

    def test_unset_preserves_host_model_budget_on_real_http(self):
        self.assert_wire_budget(8192, 8192, None)


if __name__ == "__main__":
    unittest.main()
