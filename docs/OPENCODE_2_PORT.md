# OpenCode 2 port: compatibility and qualification

Status: **work in progress, not a release or deployment approval**.

## Scope and fixed comparison points

- Awoki source baseline: `69ab64fc739d0e612ffc6688a233a037c141ba82` (0.3.0).
- Initial qualification target: OpenCode **2.4.1**, upstream commit
  `6f0514052a3c859894ad01bb14cc14dda1e44b96`.
- This target is not a claim of compatibility with every OpenCode 2.x release.
- Preserve the existing Python/MCP engine, canonical project data, evidence
  semantics and operator workflows. Third-party plugin replacements are deferred.
- Preserve the latest/safe build-selection policy, while recording the exact
  CLI/plugin/client tuple actually exercised. A running appliance must not update
  itself silently.

The baseline exposes 121 MCP tools, 27 slash commands, 11 project skills and
41 helpers under `.harness/bin/`. These are surface-inventory counts, not 121
independent behavior passes. The existing manifest/tool and command-surface
checks remain authoritative; the migration must not silently remove entries.

## Preservation matrix

| Capability | Preservation requirement | V2 acceptance |
| --- | --- | --- |
| Managed projects and sources | Preserve project identity, multiple repositories, non-Git sources, exact scope and ambiguity refusal. | Pending |
| Project/global memory | Preserve canonical continuity records, corrections, qualifications, promotions, exact reads and generated views. | Pending |
| Code retrieval | Preserve local structural/FTS work, opt-in semantic indexing, backend degradation, branch/deletion freshness, exact-search continuation and completeness boundaries. | Pending |
| Source evidence | Preserve stable evidence/reference identities, byte/revision checks and separation of discovery from proof. | Pending |
| Verification | Preserve bounded claims, contradictions, corrective budgets and acceptance records; a hook or successful request is not proof of a finding. | Pending |
| Session continuity | Preserve current-human attribution, TODO mirroring, compaction recovery, unknown-state handling, newest-user priority and concurrent-session isolation. | Pending |
| Detached work | Preserve readiness/cancellation, durable continuation identity, lease/attempt bounds and no unsolicited widening or retry loops. | Pending |
| Commands and skills | Discover and execute the existing surface without duplicate registration or permission widening. | Pending |
| Provider configuration | Preserve existing settings/models/comments, bearer and raw-header forms, rotation/reload recovery, disabled reranking and explicit embedding identity. | Pending |
| Burp and Lavish | Preserve optional workflows and explicit side-effect boundaries; no live target actions are implied by qualification. | Pending |
| Appliance lifecycle | Preserve shared Web/TUI, SSH, authentication, runtime identity, port ownership, network monitoring, startup/recreate and recovery. | Pending |
| Backup/restore | Preserve archive scope, checksums, stopped-service guards, sensitive-data opt-ins and rollback restrictions. | Pending |

## OpenCode integration changes requiring explicit checks

The V2 package family is `@opencode/cli`, `@opencode/plugin` and
`@opencode/client`, not the similarly named V1 packages. The plugin API uses a
stable ID and `setup(ctx)` with registered hooks, transforms, event subscriptions
and resource cleanup. Port implementations, not just import strings.

The migration must specifically exercise:

- Session IDs and effective MCP tool identities for direct calls and Code Mode
  inner calls; do not equate an outer `execute` with all of its inner activity.
- Durable human admission versus the pre-admission prompt hook; actual V2
  inbox/step/text/tool/compaction events rather than invented V1 event fields.
- Completed, failed, interrupted and compaction-only turns; missing evidence
  remains unknown rather than becoming success.
- Repeated plugin initialization/unload, bounded subscriptions and timers,
  restart recovery and simultaneous sessions/projects.
- Explicit TODO enablement, since the target disables TODOs by default.
- Supported compaction token budgets, since the target ignores legacy `prune`.
- Explicit external-directory approval and the V2 permission action/resource
  contract, including cross-project search. Never replace these with blanket
  approval to make a fixture pass.
- A foreground `serve` process and clients using `--server`, without starting
  a second background backend; authenticated `/api/info` and rejection of wrong
  or absent credentials.

### Configurable Web username

OpenCode 2.4.1 fixes the HTTP Basic username to `opencode`. Existing non-default
Awoki username settings must be rejected with a migration diagnostic rather than
silently ignored. No extra authentication proxy is part of this port. Operators
with a non-default username need an explicit configuration decision before use.

### Capability probing

The inspected CLI prints `opencode v2.4.1`; this is not a bare npm package version.
Version parsing must validate the documented form before constructing package
specifications or runtime receipts. Legacy `web --help` and `attach --help` can
return exit zero with the generic root help. A successful help command therefore
does not prove that the named subcommand or authentication interface exists.

## Baseline evidence

Local validation uses a dedicated, credential-free development environment:
Python 3.12.15, the checked-in Python constraints, Go 1.26.5, TypeScript 7.0.2,
and the real V1 plugin/SDK 1.19.4. It is not the operator's running installation.

The first `make validate` attempt discovered 1,134 tests and failed one backup
fixture: its FIFO-refusal assertion reached Docker Compose discovery before the
intended archive check. Neighboring archive tests already isolated that external
boundary. The fixture now mocks only the running-container query, first creates
and verifies a valid archive, then adds the FIFO and requires the exact refusal
with no archive output. **Production backup code and quiescence guards are
unchanged.** The targeted RED and GREEN runs were observed.

After that test-only correction, `make validate` passed all 1,134 tests, actual V1
SDK compilation/hook checks, parser checks, structural search golden suites and
shell syntax checks. Docker Compose configuration validation was explicitly
skipped because Compose is unavailable. This is a reproducible V1 baseline,
**not V2 acceptance**.

## Working-tree checks and remaining acceptance

The integrated surface comparison retains all 121 MCP tool names, 27 commands
and 11 skills. The MCP server source is unchanged. The helper set has grown from
41 to 42 with the explicit V2 version parser; no baseline helper was removed.
This comparison does not establish execution of every behavior.

The maintained CI now installs the exact CLI/plugin/client 2.4.1 tuple, uses the
actual SDK checker, enables real-host provider tests, and invokes the native
integration suite. A separate installation of that tuple and its type check were
exercised locally. The workflow passes `actionlint` 1.7.12. These are local checks,
not a claim that the new workflow has run on GitHub.

Combined Compose rendering passed with isolated Docker Compose 5.8.0. Actual
container execution remains blocked: `docker version` has no Server object, and
the attempted rootless PID/proc setup was denied. A zero exit from formatted
`docker info` did not establish daemon availability. No daemon was started or
host security policy relaxed.

Independent review rejected the first configuration and native-test snapshots.
Provider rename/validation defects and harness isolation, cleanup, portability
and false-positive compaction coverage are being corrected with failing tests.
Those original snapshots are not accepted merely because their existing tests
passed. The native exact-human completion limitation remains explicit until a
structural host contract and regression evidence establish otherwise.

### Repeatable developer checks

Use an isolated HOME/TMPDIR and a PATH containing the constrained Python
interpreter, TypeScript, Bun and pinned Go tools. Keep installed SDK packages
outside the source package manifest so source `latest` policy is not rewritten.
Set `AWOKI_PLUGIN_NODE_MODULES` to that dependency directory and
`AWOKI_TEST_OPENCODE_BIN` to the exact official binary when enabling real-host
configuration tests. Then run:

```sh
make validate PYTHON=/path/to/constrained/python
/path/to/constrained/python .harness/validate_opencode_plugin.py --require-sdk
make opencode-v2-test PYTHON=/path/to/constrained/python \
  OPENCODE_V2_TEST_ARGS="--cli /path/to/opencode --python /path/to/constrained/python --node-modules /path/to/node_modules --scratch-dir /path/to/disposable-scratch --evidence-dir /path/to/evidence"
```

The all-suite target must fail, not skip or downgrade, when a required native
assertion fails. Provider loopback checks are also available through
`.harness/provider_contract_probe.py --opencode-bin /path/to/opencode`, with
`--native` for the native saved-provider format. These fixtures test request
mechanics, never inference quality or live Burp behavior.

## Release gates

1. Real V2 type checking and plugin discovery; no permissive stub-only pass.
2. Existing regressions plus migration-specific negative/lifecycle tests.
3. A maintained real OpenCode 2.4.1 server/MCP integration runner with isolated
   HOME/XDG paths, synthetic loopback provider fixtures, bounded execution and
   cleanup. Synthetic inference verifies integration, not model quality.
4. A complete inventory comparison and supervised investigation journeys.
5. Container build/start, shared SSH/Web, native monitor/Qdrant, upgrade and
   rollback checks in a Docker-capable disposable environment.
6. Independent review of a frozen candidate and re-verification of corrections.

A local Docker CLI is not a working Docker daemon. Native/container gates remain
pending in the current environment. No production restart, migration, public
publication, commit or push is implied by local test success.

## Future plugin packaging

Keep three responsibilities separable: the Awoki core/MCP engine, a thin
OpenCode-specific integration, and optional Docker/operator packaging. Distinguish
installation root from each managed project/session location. Do not create a
second canonical memory store in plugin storage or require each reviewed target
to contain an Awoki installation. Packaging and replacement decisions follow
verified parity, not precede it.
