"""Keep maintained CI pointed at the qualified host, not the legacy SDK."""
from pathlib import Path
import os
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class OpenCodeV2CIContractTests(unittest.TestCase):
    def test_maintained_make_target_invokes_all_native_checks(self):
        result = subprocess.run(
            ["make", "--no-print-directory", "-n", "opencode-v2-test", "PYTHON=python3",
             "OPENCODE_V2_TEST_ARGS=--cli /fixture/opencode --python /fixture/python"],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
            env={"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "python3 .harness/tests/opencode_v2_native/run.py --suite all "
            "--cli /fixture/opencode --python /fixture/python",
        )

    def test_ci_exercises_the_real_pinned_v2_stack_and_native_suite(self):
        workflow = (ROOT / ".github/workflows/validate.yml").read_text()
        self.assertNotIn("@opencode-ai/", workflow)
        self.assertNotIn("npm view opencode-ai", workflow)
        self.assertIn("OPENCODE_TEST_VERSION: '2.4.1'", workflow)
        for package in ("cli", "plugin", "client"):
            self.assertIn(f'"@opencode/{package}@$sdk_version"', workflow)
        for required in (
            "--require-sdk", "AWOKI_PLUGIN_NODE_MODULES", "AWOKI_TEST_OPENCODE_BIN",
            "GITHUB_ENV", "GITHUB_PATH", "--suite all", "--evidence-dir",
            "provider_contract_probe.py", "--native", "--opencode-bin",
        ):
            self.assertIn(required, workflow)
        self.assertNotIn("continue-on-error: true", workflow)


if __name__ == "__main__":
    unittest.main()
