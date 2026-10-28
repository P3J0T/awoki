# Changelog

## v0.3.0 — network visibility and recovery safeguards (2026-10-28)

- Enables Docker network monitoring by default. Outbound TCP 80/443 passes through the pinned P3J0T sing-box fork; other traffic remains direct and monitored. Human-readable and JSONL logs show connection metadata without destination blocking, TLS decryption, request contents or model calls. Explicitly saved off settings remain off. See [network monitoring](docs/NETWORK_MONITOR.md).
- Keeps the workload's network namespace independent of the monitor process, checks relay and collector health, and allows new connections directly when the relay fails. Status exposes degradation and observation gaps; logs are bounded observations, not a complete audit ledger.
- Uses actual Docker TCP port bindings during runtime recreation, including adjacent ports that Docker displays as a range, while preserving checkout and service ownership checks.
- Adds backup and restore support for the saved monitoring mode and exported log history. Full backups export retained logs after writers stop; restores keep history separate from the active log volume. Ownership and quiescence checks cover both runtime variants and active MCP clients.
- Strengthens checkpoint and resume handling: a saved note retains its durable ID if later view maintenance fails; exact OpenCode message lookups have a 15-second deadline; stale event attribution, closed leads and unavailable recovery state remain explicit.
- Detects changes to generated handoff/situation files before treating semantic vectors as current. Exact note recall stays available, unchanged repeated queries avoid needless reindexing, and remote vector refresh remains explicit.
- Defers large code-index refreshes out of interactive search and bounds index-lock waits, so an unavailable or busy index can return actionable refresh guidance instead of holding the request indefinitely.
- Upgrade rehearsal: 1,131 regression tests passed without skips, plus 8 native-fixture tests, actual OpenCode SDK checks, real MCP/Qdrant upgrade and rollback checks, and authenticated SSH/Web checks preserving the same session. These synthetic-data rehearsals used cached dependencies and OpenCode 1.18.30; they did not perform provider inference or establish reliable unattended model interpretation.
- Upgrade with active work stopped and retain a verified pre-upgrade backup. Monitoring turns on at the next managed startup when no off setting exists; Docker Compose 2.24.4 or later is required. Changed generated summaries can require an explicit semantic-vector refresh while exact/text retrieval remains available. Rollback to v0.2.2 must use the pre-upgrade archive: older readers reject the new optional monitoring payloads. See [backup and restore](docs/BACKUP_RESTORE.md).
- Public package version is `0.3.0`; internal harness version is `10.25`. Structural SQLite schema 4 and extraction profile `awoki-symbol-extraction-v6` are unchanged.

## v0.2.2 — investigation continuity and reference identity (2026-09-30)

- Derives bounded goal and checkpoint pointers from ordinary saved notes, linking project handoff and session recovery without introducing another goal database. Missing saved goals remain valid exploration; competing or unavailable state requires reconciliation.
- Supplies a bounded, read-only recovery snapshot after native OpenCode compaction. Persistence acknowledgments, bounded retries and session/message identity checks protect against stale or misattributed updates.
- Preserves safe note references and omission metadata in shortened TODOs, protects corrupt work state from overwrite, and binds detached continuations to the current saved direction. Changed or unavailable direction blocks stale automatic continuation; legacy queued resumes without that binding must be deliberately rescheduled.
- Makes project search report unavailable canonical memory as unknown before retrieval or index refresh. Private, closed and superseded direction labels are excluded from current navigation; recorded unfinished task steps cannot silently become completed.
- Fixes parser reference identity collisions between distinct occurrences across supported languages. Extraction profile advances from `awoki-symbol-extraction-v5` to `awoki-symbol-extraction-v6`; explicit structural refresh reparses older-profile files. SQLite schema 4 is unchanged.
- Validation: the final implementation passed 886 tests with no skips, plus source, dependency, parser, retrieval and OpenCode SDK checks. Native Qwen tests exercised real Awoki tools, compaction, restart and handoff. They also exposed missing saved constraints/TODOs, skipped exact recall and unsupported conclusions; reliable unattended investigation continuity is not established. See [the evaluation report](docs/EVALUATION_2026-09-30.md).
- Public package version is `0.2.2`; internal harness version is `10.24`. This release strengthens storage and recovery safeguards without certifying model interpretation.

## v0.2.1 — saved source references and native completion attribution (2026-09-22)

- Returns copy-ready `continuity_sources` from source capture and rejects legacy verifier tokens in saved `sources`, evidence aliases and inherited `based_on` references before writing a note. Existing verifier tokens remain valid for verification; ordinary source paths and historical records retain their existing behavior.
- Recovers missing native completion metadata by exact message ID and attributes an ordinary post-compaction response to the current human turn only when the observed summary, compaction marker and synthetic continuation form a consistent chain. Compaction summaries, stale/replayed events, errors and conflicting or incomplete linkage cannot complete that turn.
- Keeps completion checks structural: no transcript scan or saved source/tool text is needed for attribution, and a completed turn does not establish that its answer is correct.
- Public package version is `0.2.1`; internal harness version is `10.23`. SQLite schema 4 and `awoki-symbol-extraction-v5` are unchanged; no structural reindex or data migration is required by these fixes.
- Native compatibility remains bounded by the observed OpenCode hooks and message identities. Automatic continuation with complete linkage is supported; overflow replay without that linkage remains incomplete. Live Qwen semantic/workflow limitations documented for v0.2.0 remain unresolved by this patch.

## v0.2.0 — qualified memory, findings review and shared runtime (2026-09-13)

### Retrieval and investigation continuity

- Keeps normal retrieval responses and always-loaded instructions compact while retaining detailed diagnostics and on-demand procedures.
- Adds bounded reranker input budgets and observable rate-limit cooldown/fallback behavior without changing original evidence.
- Binds saved source references to exact project/repository/revision/range and supports reopening them without reconstructing paths.
- Adds batch notes, exact paginated recall, qualified `based_on` follow-ups, and lightweight investigation checkpoints that preserve uncertainty and lead status.
- Keeps compaction summaries separate from current-user-turn completion and carries the shared execution/reliability policy through compaction.
- Requires explicit named scopes and client approval for cross-project search; multi-repository search within one project remains available normally.

### Focused findings review

- Extends `/verify` and the existing reliability records with a read-only, paginated review view; no additional memory database or slash command.
- Separates exact machine-checked/refuted propositions from evidence-attached interpretations, unknowns, stale claims and contradictions.
- Retains exact checked propositions or normalized semantics inputs, source/toolchain context and certainty boundaries in new verifier receipts.
- Preserves qualified report references in ordinary memory without certifying later paraphrases. Legacy receipts lacking exact scopes require re-verification for the new checked labels.

### Validation and limitations

- The implementation passed 724-test suites on Linux (1 skip) and macOS (13 environment-dependent skips), plus real verifier-adapter and OpenCode SDK/session-hook checks.
- Live Qwen testing completed real compaction and fresh-session recovery, but the full semantic/workflow acceptance did not pass: the model confused an index miss with file absence and did not consistently reopen reports/source or preserve report qualifications. This release remains a supervised investigation tool, not an autonomous-truthfulness guarantee. See `docs/EVALUATION_2026-09-13.md`.
- Public package version is `0.2.0`; internal harness version is `10.22`. The release marker does not change SQLite schema 4 or the current `awoki-symbol-extraction-v5` profile.

The following runtime, configuration and indexing changes are also included since v0.1.7.

### Code-index identity and transaction safety

- Fixes Tree-sitter symbol/chunk ID collisions for distinct declarations with the same name and body on one line, including minified JavaScript and TypeScript. Symbol identity now includes the exact declaration byte span and grammar node type.
- Advances the extraction profile to `awoki-symbol-extraction-v5`, so explicit structural refresh reparses previous-profile files without resetting the SQLite schema or discarding published vector membership history.
- Starts file replacement and stale-file deletion transactions before reading existing rows, closing a storage-level concurrent check-then-write race, and verifies foreign-key enforcement on every storage connection.
- Adds precise failing-file/constraint diagnostics and a standalone read-only consistency checker. Existing externally orphaned rows are reported, not silently deleted; this is not an automatic repair of previously damaged databases.

### OpenCode Web and installation

- Enables authenticated OpenCode Web by default on host loopback (`127.0.0.1:4096`) while retaining an explicit `AWOKI_OPENCODE_WEB_ENABLED=0` standalone SSH mode.
- Secures the host `.opencode-state/` and Web auth directories to `0700` and generates a persistent random Web password in ignored `.opencode-state/web-auth/password` as a single-link `0600` file instead of shipping a fixed default; explicit operator overrides remain supported.
- Mounts the auth directory read-only, copies the secret into container `/run` tmpfs as `op:op 0600`, and keeps it out of Compose service environment, runtime snapshots, diagnostics, and command-line arguments.
- Adds `awoki-opencode`, which attaches the SSH TUI to the same Web backend so browser/TUI share OpenCode sessions and Awoki session identity.
- Adds authenticated `/global/health` readiness, Web/attach CLI compatibility checks, headless-container browser-launch handling, port conflict checks, backup classification, runtime regressions, and operator documentation.
- Tracks future platform secure-storage and authenticated TLS reverse-proxy work separately; OpenCode Basic Auth currently requires the plaintext password at process launch and does not accept a hash.
- Adds per-checkout runtime-instance identity to the ignored layout marker and Compose service labels so Docker Desktop stale same-path bind mounts can be distinguished from the current checkout.
- OpenCode startup now reports and automatically removes only unambiguously stale same-path Compose containers/networks without `-v`, preserving named volumes and host Qdrant data; different-checkout project collisions fail closed with an explicit diagnostic.
- Adds `install-awoki.sh` / `make install-interactive`: a Bash-3.2-compatible guided first-run wizard that safely creates/refreshes `.env`, prompts for SSH/Web/retrieval settings, asks before stale-runtime cleanup, can choose a new Compose project name for a different-checkout collision, and optionally runs OpenCode provider/MCP setup plus runtime verification.
- Adds `bootstrap-awoki.sh` for release/source ZIP replacement: move an existing checkout aside or choose another target, optionally download an HTTPS ZIP, extract without silent deletion, create a clearly labeled local baseline HEAD when a GitHub source ZIP has no history, then enter the guided installer; existing Docker containers are left for runtime-instance reconciliation.
- Changes the Awoki tmux default to mouse-off with `set-clipboard external` for explicit keyboard copy-mode plus OSC 52 host clipboard forwarding; mouse remains an opt-in `<prefix> m` toggle for VS Code Remote-SSH/macOS terminals.
- Hardens OpenCode SSH installation completion: startup now requires a valid matching host keypair, requires the running container `authorized_keys` to match that public key, and requires a real BatchMode public-key login before startup or the guided installer can report success; `make opencode-ssh-client-check` repeats the same contract.
- Prints absolute host SSH key paths in post-install commands so copied connection commands do not depend on the current working directory.
- Uses checkout-local `.ssh-container/known_hosts` in verifier and printed/manual SSH commands, so installing/replacing Awoki never requires clearing the operator's global `~/.ssh/known_hosts`.

### Configuration safety and verification

- Makes shared-key rotation credential-only and model addition model-only; preserves disabled reranking, native TEI settings, other models, and unrelated provider configuration.
- Routes the installer through the shared configurator, follows derived reranker URLs when the base URL changes, preserves provider models/default references on rename, and consistently uses the served `jina-code-embeddings` fresh default.
- Normalizes Authorization header casing, removes stale case variants, and withholds provider error bodies from retrieval status, raised embedding errors, and reranker fallback results.
- Adds redacted configuration previews, private staged writes, write/reload rollback, pre-restart configuration checks, and one JSONC parser with trailing-comma support.
- Stores high-resolution evidence capture timestamps independent of filesystem mtimes; tied legacy timestamps report ambiguous first materialization instead of inventing chronology.
- Adds offline provider request-contract checks, configuration transition regressions, real OpenCode SDK type/session-hook validation in CI, and reviewed Python dependency constraints with resolved build inventories.
- Honors an explicit runtime-snapshot layout override in the MCP launcher, while preserving the normal appliance path for default launches.

Public releases use semantic versioning. The historical `R9.1.6.x` entries below are the internal pre-v0.1.0 development/stabilization line.

## v0.1.7 — Qdrant non-interactive readiness correction

- Fixes OpenCode-over-SSH startup failing with `the input device is not a TTY` while probing Qdrant from a temporary Compose container.
- Passes `-T` to `docker compose run` because the readiness probe supplies its Python program over stdin and must be non-interactive.
- Strengthens the Qdrant readiness regression so the fake Docker runner rejects probes that omit `-T`.
- Extends source validation to require non-TTY Compose readiness probing.
- Retains the v0.1.5 live Qdrant storage identity/write checks and v0.1.6 internal Docker-network readiness path.
- Retains `awoki-symbol-extraction-v4`; this runtime correction does not change structural extraction semantics.
- Public package version is `0.1.7`; internal harness version is `10.21`.


## v0.1.6 — Qdrant Docker-network readiness correction

- Fixes OpenCode-over-SSH startup waiting on host `127.0.0.1:6333` even though the runtime consumes Qdrant through the internal Docker service `qdrant:6333`.
- The SSH launcher now verifies readiness from a temporary `awoki-opencode-ssh` probe container on the same Compose network before the long-lived OpenCode container starts.
- Retains generic host-loopback readiness for host-mode callers and explicit operator overrides.
- Keeps the v0.1.5 live Qdrant storage identity/write probe and fail-closed startup ordering.
- Updates validation and runtime-contract regressions to the delegated Qdrant-first launcher architecture.
- Retains `awoki-symbol-extraction-v4`; runtime readiness changes do not alter structural extraction semantics.
- Public package version is `0.1.6`; internal harness version is `10.20`.

## v0.1.5 — Qdrant running-storage integrity

- Validates the actual long-lived Qdrant service container instead of relying only on a disposable Compose probe.
- Rejects stale Qdrant containers created from another Awoki checkout before semantic work starts.
- Starts Qdrant first, waits for readiness, performs a live `/qdrant/storage/collections` write probe, and only then starts the OpenCode SSH runtime.
- Routes OpenCode runtime recreation through the same Qdrant-first verified startup path.
- Retains `awoki-symbol-extraction-v4`; this patch changes runtime storage validation, not structural extraction semantics.
- Public package version is `0.1.5`; internal harness version is `10.19`.


## v0.1.4 — clean Tree-sitter extraction baseline

- Preserves the chained-call reference-identity correction and Qdrant bind-storage startup preflight from the verified v0.1.3 source.
- Fixes Tree-sitter Python class methods being emitted as `function` instead of `method` when the grammar uses a generic `function_definition` node.
- Normalizes Tree-sitter branch control-context labels such as `if_statement` to the stable language-level label `if`.
- Bumps the extraction profile to `awoki-symbol-extraction-v4` so indexes produced with the corrected symbol/control-context semantics rebuild instead of being reused.
- Public package version is `0.1.4`; internal harness version is `10.18`.

## v0.1.3 — release-integrity correction

- Corrects the public release lineage after `v0.1.2` was accidentally tagged at the preceding structural-reference-fix commit before the Qdrant preflight commit was created.
- Preserves the published `v0.1.2` tag rather than rewriting public history; `v0.1.3` is the first correctly targeted release containing the Qdrant bind-storage startup preflight.
- Retains the v0.1.1 structural call-reference identity fix and `awoki-symbol-extraction-v3`; extraction semantics are unchanged, so no unnecessary profile bump or structural-index rebuild is introduced.
- Public package version is `0.1.3`; internal harness version is `10.17`.

## v0.1.2 — Qdrant bind-storage startup preflight

- Fixes a Docker Desktop/macOS failure where Qdrant is healthy but collection creation returns HTTP 500 because `/qdrant/storage/collections` is absent or not writable from Docker's bind-mount view.
- Adds `.harness/bin/prepare-qdrant-storage`: initialization verifies the host path, while every Qdrant startup materializes and write-probes the exact mounted path using the configured Qdrant image before the service starts.
- `make docker-up` and the OpenCode-over-SSH launcher now fail early on an unusable Qdrant bind instead of discovering the problem after structural indexing and embedding work.
- Keeps the existing `data/qdrant` bind and full-backup format unchanged; no migration to a Docker named volume is required.
- Public package version is `0.1.2`; internal harness version is `10.16`.

## v0.1.1 — structural call-reference identity patch

- Fixes Tree-sitter structural indexing for nested/chained calls whose outer invocation nodes share the same start position, observed in Java method chains such as `Optional.of(...).map(...).map(...)`.
- Call-reference identity is now anchored to the exact callee/name token when the grammar exposes one; the larger invocation node remains the source/context span.
- Keeps the fail-closed reference-identity conflict check intact; the parser is corrected instead of weakening store integrity.
- Bumps the structural extraction profile to `awoki-symbol-extraction-v3`, forcing stale v2 structural indexes to be rebuilt before they are treated as current.
- Public package version is `0.1.1`; internal harness version is `10.15`.

## v0.1.0 — first public semantic release

- Includes the macOS/Docker Desktop SSH-bootstrap portability fix: no single-file `.ssh-container/authorized_keys` host bind; only the validated public key is injected and installed inside the container, while the private key remains host-only.
- Direct raw Compose startup without the Awoki launcher fails closed if the SSH public-key bootstrap value is absent.

This is the first public semantic-versioned Awoki release. It packages the stabilized R9.1.6.19 baseline without adding a new analysis mechanism solely for the version transition.

- Public release version reset to `v0.1.0`; Python package metadata is `0.1.0`.
- Keeps the J1/J2/J3-backed stabilization decisions, operator onboarding, tmux/OpenCode workflow, structured `code_exact_search`, slim `project_open`, compaction continuity, evidence/provenance, and bounded verification behavior from the internal line.
- Internal harness protocol/version is `10.14`; public release numbering and harness protocol numbering are intentionally independent.

## R9.1.6.19 — operator onboarding and J3 validation

This release adds no new analysis mechanism. J3 validated that the two R9.1.6.18 additions pay their complexity cost in realistic work: structured `code_exact_search` answered a real production-only cross-file enumeration in one complete call, while slim `project_open` removed the duplicated continuity dump without losing the prior-review pointers that were actually reused.

- Made the recommended day-to-day runtime path explicit in the public and operator docs: host Docker runtime -> SSH -> `tmux new -A -s awoki` -> OpenCode.
- Documented safe detach/reconnect behavior, the difference between SSH disconnect and container recreation, and a practical tmux window layout for OpenCode/shell/tests/logs.
- Clarified that tmux is recommended operational process continuity, not a prerequisite for Awoki correctness and not a replacement for durable Awoki project/compaction state.
- Recorded the J3 KEEP result for both `code_exact_search` and slim `project_open`; no change to `project_search` refresh semantics or `codebase_search` payload sizing.
- Bumped harness identity to 10.13 and Python project metadata to 9.1.6.19.

## R9.1.6.18 — J2 exact-search and project-open stabilization

This release implements only the two J2 changes selected for action; `project_search` refresh semantics and `codebase_search` output size are intentionally unchanged.

- Added first-class `code_exact_search` MCP backed by ripgrep, with typed patterns, match/file/count modes, bounded context, include/exclude globs, hidden/ignored-file policy, credential-stripped repository subprocesses, sensitive-match redaction, bounded pagination metadata, and no Bash/raw-CLI passthrough.
- Slimmed normal `project_open` output to repository/readiness state, current session TODO/reference work, recent prior-material pointers, and bounded continuation guidance. Dense SITUATION/HANDOFF/reflection/important-knowledge projections remain available through explicit `project_resume`, `project_handoff`, and `project_search`.
- Updated the public/maintainer diagrams and exact-search guidance so normal source navigation is: Awoki conceptual retrieval -> OpenCode Grep for simple exact lookup -> `code_exact_search` for structured ripgrep power -> `code_text_search` only for its stronger materialized exhaustive-coverage/transport contract.
- Added regressions for slim project opening and structured exact-search modes/continuation/scoping.
- Bumped harness identity to 10.12 and Python project metadata to 9.1.6.18.

## R9.1.6.17 — J1 stabilization friction fixes

This release implements only changes justified by the first realistic security-review journey.

- Clarified the normal source-navigation policy: Awoki indexed search for conceptual discovery, OpenCode Grep for ordinary exact lookup, native `rg` for complex/exhaustive exact enumeration, and `code_text_search` when deterministic exhaustive coverage or transport recovery is required. Acceptance contracts can still forbid native tools.
- Reused the existing native TODO mirror as the bounded active working set for multi-step user goals/deliverables across compaction instead of adding a separate session-intent ledger.
- Scoped compaction reference injection to references actually used by the current session (plus active acceptance references); older durable project references stay searchable but are no longer injected by recency alone.
- Added explicit `code_source_window.truncation` metadata with reasons, completion state, clipped-line list, and continuation guidance.
- Renamed generated continuity freshness presentation to `project_memory_index_current` and explicitly distinguished it from structural code-index freshness while retaining the legacy `fresh` compatibility field in machine responses.
- Stopped creating the generic two-line project-local `AGENTS.md`; exact legacy boilerplate is removed on layout maintenance, while user/project-authored rules are preserved.
- Recorded J1's keep/simplify conclusions in the usefulness-evaluation document.
- Added Mermaid diagrams for the normal investigation flow, component/data-store boundaries, and automatic-compaction continuation path so the public and maintainer docs visualize execution rather than only describe it.
- Bumped harness identity to 10.11 and Python project metadata to 9.1.6.17.

## R9.1.6.16 — Stabilization and public documentation

This release intentionally adds no new agent capability.

- Replaced the former 1,000-line front-page README with a public-facing conceptual/install/use guide.
- Preserved the previous dense operational material as `docs/OPERATOR_REFERENCE.md`.
- Added `docs/AWOKI_IDENTITY.md`, a dense maintainer/future-context identity and invariant map.
- Added `docs/USEFULNESS_EVALUATION.md`, the real security/code-review journey plan for deciding what to keep, simplify, merge, or remove.
- Updated installation guidance for the current Docker/OpenCode latest-or-safe runtime policy.
- Split documentation validation: README is checked for onboarding/mental-model guidance; the operator reference remains checked for detailed retrieval/index contracts.
- Bumped harness identity to 10.10 and Python project metadata to 9.1.6.16.

Development policy after this release: discretionary feature expansion is frozen until realistic investigation journeys demonstrate missing capability. Green internal tests alone are not sufficient evidence that a mechanism should exist.

## R9.1.6.15 — Non-self-referential acceptance correction

- Added machine-owned prior-attempt requirements to acceptance v4.
- A later bookkeeping correction can machine-pass using immutable earlier `aat_...` outcomes without predicting its own future result.

## R9.1.6.14 — Acceptance history and compaction provenance

- Immutable bounded acceptance-attempt history.
- Per-interface invocation ceilings.
- Candidate `first_materialized_in` / `observed_in` provenance.
- Ambiguity-safe natural-language reference resolution.
- Structural automatic-vs-explicit compaction trigger classification.

## R9.1.6.13 — Reference and provenance boundaries

- Human-readable durable references (`label`, `why_saved`, aliases) while stable IDs remain authoritative.
- Separate execution and acceptance-orchestration provenance.
- Canonical Awoki MCP tool identity.

## R9.1.6.12 — Compaction-safe acceptance boundaries

- Durable test contracts and machine enforcement across compaction.
- Broader agent-runtime terminal-turn anomaly detection.
- Bounded Awoki self-check MCP groups.

## R9.1.6.11 — OpenCode runtime policy and bounded runtime diagnostics

- Fresh builds can resolve latest OpenCode; operator-selected safe mode can pin an exact last-known-good version.
- Running containers remain immutable/no silent auto-update.
- Structural agent-turn diagnostics and acceptance progression support.

## R9.1.6.9–R9.1.6.10 — Verification/freshness hardening

- Bounded self-verification model.
- Non-vacuous required-claim handling.
- First-class reasoning relations and correction-budget ownership.
- Git content freshness separated from harmless repository-view metadata drift.

Earlier release history remains available in Git.
