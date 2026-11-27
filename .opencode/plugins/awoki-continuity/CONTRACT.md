# OpenCode 2 continuity adapter: corrected bounded port, NOT full parity

Target: OpenCode 2.4.1, pinned source
`6f0514052a3c859894ad01bb14cc14dda1e44b96`.

## Runtime boundary

- Configure the **directory** `.opencode/plugins/awoki-continuity`; `index.ts`
  default-exports `Plugin.define` with ID `awoki.continuity`.
- The bridge installation root derives from the module URL. `ctx.location` is
  neither the installation identity nor every observed session's source root.
- `.harness/validate_opencode_plugin.py --require-sdk` checks real, matching
  installed `@opencode/plugin` and `@opencode/client` types. This is not host
  runtime acceptance. Source package policy remains `latest`; tested resolution
  is 2.4.1, not an all-version compatibility claim.
- No new persistent store, canonical completion guard, permission policy,
  acceptance ledger or provider action is introduced here. The existing explicit
  output-token setting is preserved without adding an implicit default cap.

## Preserved / corrected adapter behavior

### Explicit output budget

The adapter reads `OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`, which the pinned host
no longer consumes itself. A defined value must be a positive safe decimal integer;
invalid values reject setup before resources are acquired without echoing the value.
Unset leaves native budgets unchanged. Typed context, compaction, title and generate
hooks apply the smaller of the existing budget and configured limit, preserving
unrelated options and tighter model/auxiliary budgets. Retained hooks are inert
after unload or session deletion.

Focused contracts cover all four request kinds. Real-host synthetic-provider HTTP
checks cover primary and completed-compaction requests, including a tighter budget
and an unset cap. Title/generate HTTP coverage and actual model token termination
are not claimed by those checks. This is request-budget preservation, not authority
attribution or full continuity parity.

### Tool identity (R1)

Awoki identity requires `info.options.namespace === "awoki"` **and** agreement
with the pinned host's effective-name algorithm: normalized tool name prefixed
by the namespace (dots replaced by underscores), separated by an underscore.
Thus `awoki_code_source_window`, not the Code Mode catalog spelling
`awoki.code_source_window`, is the effective hook identity. Direct and Code Mode
inner calls receive the exact native session unless an explicit `session_id` is
already supplied. Native/other-MCP name collisions and suffix resemblance grant
no Awoki identity. Completed acceptance bookkeeping follows the same identity;
errors never count as completed activity or successful TODO updates.

### Human admission and persistence (R2, R4)

- Only durable `session.inbox.enqueued` items tagged `user`, not pre-admission
  prompt hooks or rendered user roles, register human authority. Synthetic and
  compaction items cannot become humans.
- Observation is synchronous with subscription intake, before persistence waits.
  Persistence has one in-flight writer and one coalesced newest state per session,
  not a promise chain or subprocess for every queued intermediate admission.
  An already-issued older write settles before the newest write is issued.
- A failed current-human write can retry once on the same event-ID replay or a
  later native idle boundary. Two total attempts, exact bridge acknowledgement,
  no autonomous persistence poll. A replay of an older human cannot replace the
  newest human. Per-session durable human sequence watermarks also reject unseen
  older admissions within the same instance. This is ordering, NOT assistant
  attribution or a guarantee that no host event was missed.
- Non-admission event processing is ordered and capped at 128 queued events.
  Human/deletion/activity authority invalidation does not wait behind that queue
  or a bridge. Overflow, subscription error or EOF disables the instance, clears
  queued work and releases owned resources rather than acting on stale state.
  There is no automatic reconnect/replay or claim of complete history.
- Native `todowrite` successful structured output still feeds the bounded existing
  mirror. V2 has no upstream TODO IDs/priorities: no ID is invented; neutral mirror
  priority is explicitly `medium`. **TODO human origin is explicitly unknown**
  (`source_user_message_id: ""`). The live event reader and independent tool hooks
  have no common admission-freshness barrier. Even a locally drained queue cannot
  prove the newest host admission is visible. Do not fill a missing origin with
  the latest observed human. This preserves honesty, not full TODO-origin parity.

### Continuation authority (R3)

The existing canonical attempt, lease, lifetime and saved-direction controls remain
authoritative. The adapter additionally uses per-session epochs, deletion tombstones
and one local resume flight per session. It rechecks authority after idle lookup,
claim acquisition, canonical claim reread and final idle lookup, before issuing
synthetic admission. Canonical reread must still match continuation ID, generation,
claim timestamp and lease, with the **complete canonical claim-time scope rule**
(RR1), not just passive `status.scope_conflict`. A nonempty attached origin forbids
resumption after detachment even though passive status reports `false`; an explicit
managed-project continuation scheduled while unattached remains permitted. Missing
or non-string project/origin/current-project fields fail closed. The final idle
lookup is followed by another canonical claim/scope read, so an external detach
during that await cannot use an earlier scope snapshot to authorize issue.
A newer observed admission, activity or deletion invalidates an older flight;
stale replies cannot rearm it. Reads still are not atomic cross-process admission.

A pre-issue invalidated claim may be released only after the same canonical claim
is reread; release carries its existing generation guard and does not rearm a local
timer. A replacement claim is not released. Deletion instead owns canonical
cancellation. If ownership cannot be confirmed, retain the bounded lease rather
than mutate uncertain state. The existing canonical release API guards generation,
not a unique lease token: this is not an atomic cross-process lease-CAS guarantee.

### Host waits and exact effect limits (R5)

The pinned Promise adapter (`packages/plugin/src/promise/adapter.ts:299-314,
677-687`) ignores a second `{signal}` argument on session APIs. Registration disposal
is plugin-scoped (`:208-215,246-250`), but it does not cancel separately issued API
Promises. The adapter therefore no longer passes misleading cancellation options.
It bounds **its own waits** for `session.get` and `session.synthetic` to 15 seconds
and releases those waits/deadlines on unload. Late resolutions cannot trigger
further plugin bridge work or a new synthetic issue after unload.

**This does not cancel the underlying host operation.** `Session.synthetic` is
uninterruptible (`packages/core/src/session/synthetic.ts:15-49`); an operation
issued before unload, a newer human or deletion can still commit afterwards.
A local Promise race cannot undo admission, and no public atomic compare-human-
epoch/admit operation is available in this Promise boundary. Switching registration
APIs alone would not remove the uninterruptible admission gap. No late-commit-free
host guarantee is claimed.

Once a V2 synthetic call is issued, rejection, timeout, invalid receipt or unload
is not proof of non-admission. Such an ambiguous generation is **not** released or
automatically retried. Its claim is retained. New instances also refuse automatic
reclaim of V2 records already in `claimed` state, even after lease expiry: the record
cannot distinguish a crashed pre-issue flight from a committed but unacknowledged
admission. Explicit reconciliation/rescheduling is required. This intentionally
withholds automatic claimed-lease crash recovery rather than risk duplicate actions;
it is a continuity limitation, not a completed parity requirement. New explicit
generations can still follow the existing canonical scheduling controls.

### Changed files (R6)

`session.step.ended.files` (and the corresponding failed-step schema) already has
exact session linkage. The adapter projects it to existing session-scoped
`file.edited` activity **before** the ordered idle checkpoint. Only relative paths
are sent: no source contents, prompt, reasoning, tool result or tool arguments.
The bounded projection examines at most 256 entries, emits at most 30 distinct
paths, accepts at most 2,048 characters per path and 8,192 total characters.
Absolute/traversal/empty-segment/control-character, backslash and colon paths are
rejected, not repaired or truncated into new identities. Duplicate event IDs do
not duplicate the projection within the bounded deduplication window. Unlocated
watcher events are never assigned by load location or neighboring-event guesses.

RR2 qualifies the actual Python activity/persistence/checkpoint chain, not only
outgoing argv. `.github`/`.env` and supported significant internal whitespace are
preserved exactly. The unchanged canonical source-reference schema strips outer
whitespace and caps paths at 1,000 characters; the bridge explicitly refuses those
unsupported identities (`ignored: unsupported_path_identity`) **before persistence**,
rather than fabricating trimmed/truncated checkpoint references. Adapter admission
up to 2,048 characters is an intake bound, not a promise of canonical support.
Legacy absolute paths inside the installation root still become exact relative
references; traversal/ambiguous spellings are rejected before pathlib can collapse
them. Dot-directory exclusions (`.git`, `.harness/state`, caches) apply to the true
identity, not to a dot-stripped name. No-RAG file **bodies** are never read or sent;
path-only operational references do not constitute source indexing/embedding.

RR3 separates historical file-fact scope/lifetime tokens from revocable human and
continuation epochs. Already-observed ended/failed-step paths remain ordered across
new humans or execution starts, including interruption between multiple path writes.
This does not run stale terminal/idle/compaction work or attribute an old assistant
to a new human. Deletion/recreation and unload/EOF/overflow discard queued history.
Exact Awoki project open/create/resume/pause hooks invalidate historical scope for
the explicit target `session_id`, including calls originating from another session;
a failed attempted scope change is conservatively invalidating. The real Python
attachment guard still refuses activity while detached. Neither these local tokens
nor the unchanged session-only bridge provide atomic historical project binding
against an unobserved external detach/re-attach/switch: a session-only write can
still land in a newly attached project. Preventing that requires a canonical
observation-time scope identity plus expected-scope compare-and-record contract;
it is not established by local tokens. No such extra canonical edit or new ledger
is included in this bounded correction.

## Other retained boundaries

- Real step/text/reasoning/tool events preserve structural diagnostics only. The
  pre-existing bounded TODO prose payload is the stdin-only exception needed for
  canonical redaction; other private bodies do not reach bridge metadata.
- Native compaction completion reason distinguishes automatic/manual triggers.
  Compaction is never an assistant answer. Event-ID deduplication retains the
  latest 1,024 observed IDs per instance, not durable exactly-once delivery.
- Recovery is transient, adds no system message or durable input, and reads once
  on initial session use, then once per observed completed compaction. It does
  not parse checkpoint prose or fabricate a summary ID. Structural request shape
  is rechecked across the read; races leave explicit unknown, not repeated reads.
- Cleanup owns subscription, bootstrap/continuation timers, bridge subprocesses,
  local host waits and queued event work. It cannot retract already-issued commits.
- `engine.ts` retains normalized legacy transcript attribution/recovery. V2 never
  registers those legacy hooks. The only V1 adapter is test-only
  `.harness/tests/fixtures/legacy_continuity_adapter.ts`. Historical privacy/race/
  exact-parent/witness tests remain meaningful but are not V2 runtime proof.

## Unresolved public-host blockers / integration gates

**Exact current-human completion is NOT ported (G1).** The public Assistant/Step
records have no host-selected human parent/authority edge, not merely a differently
named field. Request inclusion, current/latest delivered human, timestamps and
execution boundaries do not supply it. V2 terminal receipts deliberately retain
empty `parent_message_id`; canonical exact-parent and compaction-witness guards
are unchanged. Never fabricate witness IDs or completion from summaries or
`execution.succeeded`. See `evidence/attribution-investigation.md` in the parent
research workspace. Full functionality-preserving acceptance remains blocked.

Additional limitations:

- No atomic native admission-freshness/continuation-issue guarantee; already-issued
  host synthetic work may commit late. Ambiguous/claimed restart recovery is held,
  and TODO origins remain unknown as detailed above.
- Live-only event loss, reorder/replay across restart and deduplication-window
  expiry are not repaired by a new durable event store. Per-instance watermarks
  cannot reconstruct missing facts. Compaction writes are not durably event-ID-
  idempotent across restart.
- Real server loading, Code Mode wire journeys, plugin reload/removal,
  provider/model behavior and concurrent-project acceptance require the repaired
  independent isolated native harness. These are not established by SDK types or
  mocked host/bridge scheduling tests.
- Native provider replacement windows, compaction requests without any user row,
  source snapshots beyond the bounded path projection, and cross-process same-
  generation lease mutation require separate qualification.

No Awoki MCP is connected in this development environment. Local tests are not
durable Awoki gate receipts. No deployment, credentialed provider journey or unsafe
legacy native-E2E helper was run for these fixes.
