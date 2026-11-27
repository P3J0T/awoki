# Real OpenCode 2.4.1 integration gates

Maintained **test slice**, not a substitute for the port implementation. This
executes the installed OpenCode CLI/server and the subject checkout's actual
Python MCP server. It never manufactures host events, transcripts, ledgers,
assistant parents, compaction witnesses, or successful tool results.

## Portable runner

```sh
# Select installed, pinned executables/dependencies and the checkout to test.
PY=/path/to/pinned/venv/bin/python
CLI=/path/to/opencode
ROOT=/path/to/subject-checkout
NODE_MODULES=/path/to/pinned/node_modules
TEST=/path/to/this/directory/run.py
SCRATCH=$("$PY" -c 'import tempfile; print(tempfile.gettempdir())')
EVIDENCE=/path/to/disposable-test-evidence
"$PY" "$TEST" --root "$ROOT" --cli "$CLI" --python "$PY" \
  --node-modules "$NODE_MODULES" --scratch-dir "$SCRATCH" \
  --evidence-dir "$EVIDENCE" --suite all
```

* `support`: clean environments, system-config refusal, redaction/log bounds,
  partial-startup descriptor accounting and post-launch readiness-failure cleanup,
  detached-child/forced-host/unresponsive-host/runner-death cleanup, relocated
  runner and directory-plugin copying, and fail-closed compaction predicates.
* `transport`: actual CLI/auth/config, adversarial parent-config exclusion,
  known native V2 fixture registration, synthetic local inference, native TODO /
  compaction / restart, exact 121-tool MCP catalog and six safe direct calls,
  and a separate real Code Mode safe call plus rejected nested input.
  **Transport success is not port acceptance.**
* `port`: actual subject directory plugin registration; omitted-session injection
  for direct and Code Mode calls; nested success/error outcomes; two overlapping
  different-session prompts with session-specific MCP output attribution and
  independent ledgers; TODO mirror, new completed
  compaction with witness delta, human identity/generation preservation, newest
  human precedence, restart persistence and a newly correlated MCP status read.
* `budget`: actual primary and completed-compaction HTTP output budgets with an
  explicit cap, a smaller model budget and no cap. The selected subject/candidate,
  CLI, Python, SDK, scratch and evidence paths are reused without extra environment
  selectors. A separate helper instance keeps temporary roots out of other suites.
* `all`: all cases, continuing after independent failures. `--list` lists cases.

Defaults: root is the checkout containing this runner; CLI is discovered on PATH;
Python is the current interpreter **without resolving its venv symlink**; scratch
is `tempfile.gettempdir()` (honors TMPDIR); evidence is this directory's `evidence/`.
`--node-modules` defaults to nonempty `AWOKI_PLUGIN_NODE_MODULES`, otherwise
`ROOT/node_modules`. `--dependency-root` is an alias for `--node-modules`.
Nested runner invocations forward every selected root, executable, dependency,
scratch, evidence and optional plugin input rather than rediscovering defaults.

The default plugin is the entire `.opencode/plugins/awoki-continuity/` directory,
including sibling imports/assets. `--plugin` accepts a file or directory **inside
ROOT**. The candidate is copied to a disposable installation; the selected
node_modules is linked there. Nothing is installed, committed, deployed, or run
against the checkout's canonical runtime state. Relocation tests deny original
source/dependency accesses with an audit hook, without touching the real toolchain.
The budget suite requires a directory candidate with `index.ts`; it never silently
substitutes the default candidate for an explicitly selected `--plugin`.

## Isolation and ownership prerequisites

Every host has a fresh HOME/XDG namespace, TMPDIR, test projects/global root,
loopback ephemeral port and random Basic Auth password. Child commands use an
explicit allowlist through `env -i`; MCP gets a separate `env -i` without the host
password or OpenCode controls. No provider credentials/proxies are inherited.
Models fetch, updates, automations, sharing, warming and automatic/background
compaction are disabled. Only loopback synthetic inference is configured. Its
fixed token is not a provider credential. No Burp, remote inference/embedding,
Qdrant, Docker daemon or Compose is invoked.

**Fresh HOME alone is insufficient.** For the pinned CLI,
`OPENCODE_CONFIG_PROJECT_DISABLE=1` disables ancestor/project discovery; the
fixture's exact `opencode.json` is supplied through `OPENCODE_CONFIG_CONTENT`.
Explicit plugin/MCP entries remain available without project discovery. The CLI
has no exposed `Config.Options.system=false` setting: before each host launch the
runner refuses a present `/etc/opencode` (even empty or a dangling symlink).
Other platforms fail closed rather than claiming unverified MDM/system exclusion.
The absence check assumes a stable trusted host, not hostile concurrent mutation.

Cleanup requires Linux `/proc`, `PR_SET_CHILD_SUBREAPER`, `pidfd_open` and
`pidfd_send_signal`. A **separate owner process per Child** adopts orphaned and
setsid/double-forked MCP children. It signals only its direct children using
pidfds after parent/starttime checks; adopted descendants are rescanned/reaped.
It never scans by name, kills shared groups, or makes this worker a shared
subreaper. A control pipe's EOF also cleans up after runner death. TERM escalates
to KILL after 0.4 seconds, the owner budget is 4 seconds and the caller wait is
6 seconds. Surviving/uninterruptible children or failed ownership prerequisites
are hard errors. Killing the owner itself with SIGKILL is outside this guarantee.
This is lifecycle isolation and credential minimization, **not a security sandbox**.

Pipe acquisition is exception-safe before the owner starts: every allocated end
is registered for closure immediately. Only a successful owner launch transfers
the report/control runner ends to `Child`; launch-only ends are closed locally.
Readiness failure after transfer still closes control to trigger the same bounded
EOF-driven cleanup. Failure tests account for exact open descriptors across
repeated first/second allocation errors, injected Popen errors and missing cwd;
unrelated pipe endpoints and a separately launched process remain usable/alive.

The suite alarm is 240 seconds; startup, HTTP requests, eventual reads and cleanup
are bounded separately. Sanitized host logs retain at most their last 128 KiB
with an explicit truncation marker. Generated passwords/Basic headers are
redacted. Inference bodies stay in memory, not evidence. The transparent stdio
relay forwards actual MCP bytes unchanged, recording only method/tool/session
metadata, never tool outputs or other arguments.

## Fail-closed acceptance and reporting

Concurrent inference requests `session_work_status({})` without a session ID.
The real MCP server derives a bounded `session_key` from the adapter-injected ID.
Each result persisted by the host must contain the key of that result's originating
session, in addition to the exact wire-ID multiset and independent human ledgers.
Swapping IDs therefore returns the other session's key and fails, even when all
calls completed and both ledgers are otherwise correct. A counterexample unit
test drives this actual concurrent gate with correct versus swapped outputs;
those mocked negative/control results are predicate tests, not native execution.
No extra argument, tool output body, or inference content is added to wire logs.

Compaction snapshots the ledger and host messages **before** the request. It
requires a newly completed host compaction, a strictly advanced durable
`compaction_generation`, and unchanged last-human ID and human-turn generation
before another human is admitted. A witness that was positive beforehand cannot
pass. No assistant parent or compaction provenance is synthesized.

Restart saves prior tool-call IDs and the wire offset. Its status assertion
requires script exhaustion, exactly one fresh persisted `session_work_status`
result and a new real MCP request scoped to the reopened session, not an old
successful result. Continuity stages use separate subtests and print attempted /
NOT_REACHED stages, so an earlier assertion failure does not silently certify
later stages. Inside a failed stage, assertions following its failure are not
proved and must be reported as not reached.

Catalog equality means exactly the manifest's 121 deduplicated list-valued tool
names, **not execution of all 121 tools**. The inference wire is synthetic; these
are mechanics tests, not model-quality or supervised investigation certification.
Pinned public Assistant/Step schemas omit V1 parentID: exact current-human
completion attribution remains unknown in the adapter and is not certified by
these gates, an idle event, a summary, or successful execution. Green selected
checks would not establish full migration parity.

Keep the exact invocation and selected inputs with the emitted evidence logs.
Failures remain nonzero, with no expectedFailure or skip used to hide an unavailable
capability. Budget checks verify serialized limits against a synthetic provider,
not a real model's token termination; title/generate HTTP coverage is not claimed.

## Source contract

Inspected target: OpenCode 2.4.1, upstream commit
`6f0514052a3c859894ad01bb14cc14dda1e44b96`, installed matching plugin/client SDKs.
Relevant source: `packages/cli/src/server-process.ts`; core config discovery;
protocol server/config/plugin/MCP/session/message groups; schema config/message /
inbox; core compaction, tool/runtime and Code Mode; promise tool-hook adapter.
In particular core `effectiveName` uses **namespace + underscore**, while the
Code Mode catalog's qualified path uses **namespace + dot**. Do not substitute
one identity representation for the other in production hook matching.

`make opencode-v2-test` and CI invoke `--suite all`, including budget cases. Focused
adapter-budget tests stay in the ordinary unit suite; real-host budget tests live
here so Python-only discovery does not acquire a new unconditional host requirement.
Read the pinned source before changing contracts and rerun the maintained gates
without weakening them.
