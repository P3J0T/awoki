"""Focused request-budget contracts using the production adapter and real V2 SDK/Bun.

Bridge subprocess responses below are test fixtures, not a model/runtime parity claim.
Every invocation uses a fresh HOME and an allowlisted, credential-free environment.
"""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
# Dependencies, runtime executable and scratch are independent inputs. CI installs
# Bun on PATH; SDK packages must not imply a platform-specific Bun installation.
MODULES = Path(os.environ.get("AWOKI_PLUGIN_NODE_MODULES") or ROOT / ".opencode/node_modules").resolve()
BUN = shutil.which("bun")
SAFE_PATH = os.pathsep.join(([str(Path(BUN).parent)] if BUN else []) + [os.defpath])
SCRATCH = Path(tempfile.gettempdir())

SCRIPT = r'''
import assert from "node:assert/strict";
const {default: plugin} = await import(process.argv[2]);
const scenario = process.argv[3];
const hooks = new Map();
let signal, finish, spawns = 0;
// Isolate the unchanged engine's bridge; no child process or credential is used.
Bun.spawn = () => {spawns++; return {
  stdout: new Response("{}").body, stderr: new Response("").body,
  exited: Promise.resolve(0), kill() {},
}};
const ctx = {
  location: {directory: "/not-the-installation"}, options: {},
  session: {hook: async (name, fn) => hooks.set(name, fn)},
  tool: {hook: async () => {}},
  event: {subscribe(options) {
    signal = options.signal;
    signal.addEventListener("abort", () => finish?.({done: true}));
    return {[Symbol.asyncIterator]() {return this}, next() {
      return signal.aborted ? Promise.resolve({done: true}) : new Promise(resolve => {finish = resolve});
    }};
  }},
};
if (scenario === "malformed") {
  let error, cleanup;
  try {cleanup = await plugin.setup(ctx)} catch (cause) {error = cause}
  await cleanup?.();
  assert.ok(error instanceof Error, "a defined malformed limit must reject setup");
  assert.ok(error.message.includes("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"));
  assert.ok(error.message.includes("positive") && error.message.includes("integer"));
  assert.ok(error.message.includes("unset"), "operator must be told how to use defaults");
  const value = process.env.OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX;
  if (value) assert.ok(!error.message.includes(value), "never echo a malformed value");
  assert.equal(hooks.size, 0, "reject configuration before registering hooks");
  assert.equal(signal, undefined, "reject configuration before subscribing");
  await new Promise(resolve => setTimeout(resolve, 220));
  assert.equal(spawns, 0, "reject configuration before creating timers or bridge work");
  console.log(JSON.stringify({scenario, status: "passed", spawns}));
  process.exit(0);
}
const cleanup = await plugin.setup(ctx);
try {
  const provider = {reasoning: {effort: "low"}, opaque: [1, 2]};
  const options = {temperature: 0.23, topP: 0.7, providerExtension: provider};
  const request = {sessionID: "ses_budget", agent: "build", model: {providerID: "fixture", id: "model"},
    messages: [], system: [], tools: {}, options};
  if (scenario === "smaller") options.maxTokens = 1024;
  const original = structuredClone(request);
  assert.ok(hooks.has("context"), "production primary request hook must be registered");
  await hooks.get("context")(request);
  if (scenario === "primary") {
    assert.equal(options.maxTokens, 4096, "configured legacy cap must reach V2 primary request options");
    delete request.options.maxTokens;
    assert.deepEqual(request, original, "do not rewrite unrelated request/model/sampling/provider metadata");
    assert.equal(options.providerExtension, provider, "retain provider option object identity");
  } else if (scenario === "unset") {
    assert.deepEqual(request, original, "unset means no implicit legacy/default cap");
    for (const name of ["context", "compaction", "title", "generate"]) {
      for (const existing of [undefined, 1024, 65536]) {
        const options = {temperature: 0.12, providerExtension: provider};
        if (existing !== undefined) options.maxTokens = existing;
        const before = structuredClone(options);
        await hooks.get(name)({...request, options});
        assert.deepEqual(options, before, `unset leaves ${name} options unchanged`);
        assert.equal(options.providerExtension, provider);
      }
    }
  } else if (scenario === "valid") {
    const expected = Number(process.argv[4]);
    for (const name of ["context", "compaction", "title", "generate"]) {
      for (const existing of [undefined, 0, 1, 1024, 8192, 65536]) {
        const options = {temperature: 0.12, providerExtension: provider};
        if (existing !== undefined) options.maxTokens = existing;
        await hooks.get(name)({...request, options});
        assert.equal(options.maxTokens, Math.min(existing ?? expected, expected));
        assert.equal(options.temperature, 0.12);
        assert.equal(options.providerExtension, provider);
      }
    }
  } else if (scenario === "cleanup") {
    await cleanup();
    for (const name of ["context", "compaction", "title", "generate"]) {
      const options = {temperature: 0.12};
      await hooks.get(name)({...request, options});
      assert.deepEqual(options, {temperature: 0.12}, `late ${name} hooks are inert after unload`);
    }
    const again = await plugin.setup(ctx);
    try {
      const options = {maxTokens: 2048};
      await hooks.get("context")({...request, options});
      assert.equal(options.maxTokens, 2048, "reload starts a fresh cap lifecycle without raising existing budgets");
    } finally {await again()}
  } else if (scenario === "auxiliary") {
    for (const name of ["compaction", "title", "generate"]) {
      assert.ok(hooks.has(name), `${name} must use the supported request hook`);
      for (const existing of [undefined, 1024, 8192]) {
        const options = {temperature: 0.12, providerExtension: provider};
        if (existing !== undefined) options.maxTokens = existing;
        const aux = {...request, options};
        await hooks.get(name)(aux);
        assert.equal(options.maxTokens, Math.min(existing ?? 4096, 4096), `${name} respects configured and smaller budgets`);
        assert.equal(options.temperature, 0.12);
        assert.equal(options.providerExtension, provider);
      }
    }
  } else if (scenario === "smaller") {
    assert.equal(options.maxTokens, 1024, "never increase an existing smaller primary budget");
    assert.deepEqual(request, original);
  } else throw new Error(`unknown scenario: ${scenario}`);
} finally {await cleanup?.()}
assert.equal(signal.aborted, true);
const count = spawns;
await new Promise(resolve => setTimeout(resolve, 220));
assert.equal(spawns, count, "unload must leave no bridge/bootstrap work");
console.log(JSON.stringify({scenario, status: "passed", spawns}));
'''


class OutputLimitTests(unittest.TestCase):
    def run_scenario(self, scenario: str, limit: str | None = "4096", expected: str = "4096"):
        self.assertIsNotNone(BUN, "real Bun must be installed on PATH")
        versions = [json.loads((MODULES / "@opencode" / name / "package.json").read_text())["version"]
                    for name in ("plugin", "client")]
        self.assertEqual(versions, ["2.4.1", "2.4.1"], "this contract is pinned to actual V2.4.1")
        with tempfile.TemporaryDirectory(prefix="awoki-output-limit-", dir=SCRATCH) as td:
            script = Path(td) / "exercise.ts"
            script.write_text(SCRIPT)
            env = {"HOME": td, "TMPDIR": str(SCRATCH), "LANG": "C.UTF-8",
                   "PATH": SAFE_PATH, "NODE_PATH": str(MODULES)}
            if limit is not None:
                env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = limit
            result = subprocess.run([str(BUN), str(script),
                                     str(ROOT / ".opencode/plugins/awoki-continuity/index.ts"), scenario, expected],
                                    cwd=td, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"status":"passed"', result.stdout)

    def test_unset_leaves_every_request_budget_and_option_unchanged(self):
        self.run_scenario("unset", None)

    def test_positive_decimal_limits_and_primary_existing_budgets(self):
        for value, expected in (("1", "1"), ("0004096", "4096"),
                                ("9007199254740991", "9007199254740991")):
            with self.subTest(limit=value):
                self.run_scenario("valid", value, expected)

    def test_unload_makes_retained_hooks_inert_and_reload_is_fresh(self):
        self.run_scenario("cleanup")

    def test_malformed_defined_limits_reject_without_values_or_resources(self):
        for value in ("", "0", "-1", "1.5", "1e3", " 4096 ", "4096\n", "4096\r", "0x1000", "NaN", "Infinity",
                      "9007199254740992", "PRIVATE_TOKEN_SHOULD_NOT_APPEAR"):
            with self.subTest(value_kind="empty" if not value else "invalid"):
                self.run_scenario("malformed", value)

    def test_auxiliary_request_hooks_preserve_cap_and_smaller_budgets(self):
        self.run_scenario("auxiliary")

    def test_smaller_primary_budget_is_not_increased(self):
        self.run_scenario("smaller")

    def test_configured_cap_reaches_primary_options_without_other_changes(self):
        self.run_scenario("primary")


class OutputLimitPortabilityTests(unittest.TestCase):
    def test_relocated_checkout_with_sdk_only_prefix_and_bun_on_path(self):
        """Run the seven contracts, never this subprocess regression recursively."""
        bun = shutil.which("bun")
        if bun is None:
            self.fail("real Bun must be installed on PATH")
        with tempfile.TemporaryDirectory(prefix="awoki-output-relocated-") as td:
            base = Path(td)
            checkout = base / "checkout"
            tests = checkout / ".harness/tests"
            tests.mkdir(parents=True)
            shutil.copy2(__file__, tests / Path(__file__).name)
            shutil.copytree(ROOT / ".opencode/plugins/awoki-continuity",
                            checkout / ".opencode/plugins/awoki-continuity")
            # A CI dependency prefix has SDK packages, not an @oven Bun package.
            modules = base / "dependencies/node_modules"
            modules.mkdir(parents=True)
            for name in ("plugin", "client"):
                target = modules / "@opencode" / name
                target.parent.mkdir(exist_ok=True)
                target.symlink_to((MODULES / "@opencode" / name).resolve(), target_is_directory=True)
            self.assertFalse((modules / "@oven").exists())
            scratch = base / "chosen-scratch"
            scratch.mkdir()
            home = base / "home"
            home.mkdir()
            env = {"HOME": str(home), "TMPDIR": str(scratch), "LANG": "C.UTF-8",
                   "PATH": str(Path(bun).parent) + os.pathsep + os.defpath,
                   "AWOKI_PLUGIN_NODE_MODULES": str(modules), "PYTHONDONTWRITEBYTECODE": "1"}
            # Select only the original class: discovery here would recurse. Audit
            # actual tempfile creation, not just the SCRATCH constant's spelling.
            child = '''import os, sys, unittest
from pathlib import Path
import test_opencode_v2_output_limit as contract
scratch = Path(os.environ["TMPDIR"])
def check_tempfile(event, args):
    if event == "tempfile.mkdtemp":
        assert Path(args[0]).parent == scratch, "scenario ignored selected TMPDIR"
sys.addaudithook(check_tempfile)
suite = unittest.defaultTestLoader.loadTestsFromTestCase(contract.OutputLimitTests)
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not result.wasSuccessful())
'''
            result = subprocess.run([sys.executable, "-c", child],
                                    cwd=tests, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 7 tests", result.stderr)
            self.assertEqual(list(scratch.iterdir()), [], "scenario tempfiles must be cleaned up")


if __name__ == "__main__":
    unittest.main()
