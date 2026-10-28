# Network monitoring

The monitor is on by default for Awoki's Docker launchers. It sends outbound TCP
connections on ports 80 and 443 through the pinned P3J0T sing-box fork on IPv4 and
IPv6. Other traffic remains direct and is observed in the same container network
namespace. It adds no destination blocks, TLS interception,
DNS rewriting or model calls. This is an activity monitor, not an egress firewall.

## Ports, protocols and ECH

Routing follows the transport and destination port, without guessing the application:

| Traffic | Route while the relay is healthy | Monitoring |
| --- | --- | --- |
| TCP 80 / 443, including non-HTTP bytes and ECH | Transparent proxy | Connection metadata |
| Other TCP ports, including alternate HTTPS and TCP DNS | Direct | Connection metadata |
| UDP on any port, including DNS and UDP 80 / 443 | Direct | Connection metadata |
| ICMP / ICMPv6 | Direct | Available conntrack metadata; no TCP/UDP ports |

ECH passes through without inspection or decryption. An accepted ECH connection,
a fragmented ClientHello, and an endpoint's ECH rejection/retry remain decisions
of the client and server. The monitor does not force a plaintext-name retry or
downgrade. It does not inspect ordinary TLS SNI either: the hostname stays unknown
with or without ECH. IP addresses, ports, transport, timing and available counters
remain observable. UDP 443 is not labeled QUIC merely because it uses that port.

## Start and inspect

Use Docker Compose 2.24.4 or later with Linux containers and support for the
per-namespace `net.netfilter.nf_conntrack_acct` sysctl. The production profile
requires this setting for byte accounting; Docker must accept it when creating
the namespace owner. A checkout without a saved setting starts with monitoring on.
An explicitly saved `off` setting is preserved. From the host checkout, finish
active work and stop the runtime before upgrading or changing its network mode:

```sh
make opencode-ssh-down
make opencode-ssh-build
make opencode-ssh-up
.harness/bin/awoki-network-monitor status
.harness/bin/awoki-network-monitor logs --follow
.harness/bin/awoki-network-monitor logs --json --tail 100
```

`enable` and `disable` save the choice in the ignored `.network-monitor/mode`
file. These commands only configure the next startup; they never interrupt a
running session. Changing modes while services are running is refused.
Selection order is `AWOKI_NETWORK_MONITOR=1` or `0` in the shell, then the saved
setting, then the default of on. Reading status does not create a saved setting.
Use Awoki's Make commands or `.harness/bin/awoki-compose` so the selected overlay
is included. Raw `docker compose` does not apply the monitor default or saved
setting; host-local MCP is also outside this Docker monitoring profile.

Upgrading a checkout without a saved setting selects monitoring on its next
managed startup. Already running containers keep their current network setup;
stop them before rebuilding and restarting. If the old runtime needs to be
stopped using the base profile, run `AWOKI_NETWORK_MONITOR=0 make opencode-ssh-down`
(or `AWOKI_NETWORK_MONITOR=0 make docker-down` for standalone MCP). Reconnect
clients after startup. A configured but stopped gateway is not active monitoring.

To turn it off, stop the runtime, run
`.harness/bin/awoki-network-monitor disable`, and start it again. Existing named
volumes are retained. Do not use `down -v` for a mode change.
To re-enable a previously disabled checkout, stop it, run
`.harness/bin/awoki-network-monitor enable`, then build and start it again.
For a one-command opt-out, prefix the relevant Make command with
`AWOKI_NETWORK_MONITOR=0`; this leaves the saved choice unchanged.

For standalone MCP, stop its current session and services with `make docker-down`,
configure the mode, then use `make docker-build` and the normal MCP launcher.
Select `--runtime mcp` for status and logs. One Compose project supports one runtime
variant. Use separate Compose projects/checkouts for simultaneous standalone MCP
and OpenCode runtimes.

Qdrant readiness is checked from the workload's Docker network, including for
standalone MCP. It does not depend on a published host port. A successful
`/readyz` response is required; only a missing or unsupported readiness endpoint
permits the compatibility check at `/`. An explicit unready response, redirect
or authentication error cannot be hidden by a successful root page. The Python
HTTP probe has a precise total deadline. The host fallback used when only curl
is available uses a coarse clock and may take roughly two extra seconds because
of rounding. Docker startup and diagnostic collection are separate.

Several standalone MCP clients can share the running monitor. Starting another
client preserves the network owner used by existing sessions. If an external
operation leaves a client in an old network namespace, status reports
`workload_namespace_mismatch` and a new launch asks you to disconnect and reconnect
those clients. Existing sessions are not killed automatically.

## Read the activity

Human-readable rows show the time, runtime, event, path, transport, destination,
available byte counters and observed duration. `--json` emits JSON Lines with the
same facts. Logs are saved in a dedicated Docker volume that the workload does not
mount. Each format rotates at 1 MiB with three backups; container stdout is also
bounded. Logs may contain private IP addresses and activity timing.

| Value | Meaning |
| --- | --- |
| `proxy` | The observed connection tuple was redirected through sing-box. |
| `direct` | Direct traffic, including the relay's outgoing network leg. |
| `fallback_direct` | An unredirected TCP 80/443 flow start was observed while that family’s proxy was inactive. |
| `flow_start`, `flow_update`, `flow_end` | Connection events, not individual HTTP requests. |
| `hostname: null`, `process: null` | These identities were not observed. |
| `observed_duration_ms: null` | The flow's start was not retained or observed. |

Byte counters describe network legs, including network headers. Do not sum both
proxy and direct legs as unique traffic or treat repeated updates as additional
bytes. A keep-alive connection may carry many requests. UDP flow ends can arrive
later than the application exchange. There is no billing or request-count claim.
The namespace also contains inbound, loopback and relay traffic; these records are
not exclusively internet egress. Local health traffic on `127.0.0.1:15081` and
`:15082` is recorded too; those ports do not exempt a caller from monitoring.
Conntrack visibility depends on the kernel; this is not packet capture.

The collector does not read request headers, URL paths, cookies, bodies or TLS
contents. Hostnames and process identities remain unknown rather than being guessed
from an address. Raw relay diagnostics are drained and counted without persisting
their text. Logs are not automatically saved into Awoki memory or retrieval indexes.

## Backup and saved history

Both backup modes preserve the saved monitoring setting and existing exports in
`.network-monitor/archives/`. Full backup also exports the retained log volume
after services stop. Portable backup includes only exports already saved; use
`.harness/bin/awoki-network-monitor export --runtime mcp` (or `opencode`) after
stopping writers when a fresh portable copy is needed.

Restore keeps historical human-readable and JSONL files separate from the active
monitor volume and does not reload old supervisor state. Existing destination
volumes are not replaced. See [backup and restore](BACKUP_RESTORE.md) for settings,
overwrite protection and archive compatibility.

## Failure and recovery

A local forwarding probe checks that sing-box can actually relay bytes. Its TCP
listener on `127.0.0.1:15081` forwards only to the local echo endpoint on `:15082`;
request bytes cannot select a different destination. It is not a SOCKS or HTTP
proxy. Fresh challenges reuse a connection for at most two seconds, then open a
new one to check accepting and dialing as well as established forwarding. Both
local legs generate metadata, so health checks also consume the bounded log
retention even when the workload is idle. The
echo endpoint bounds concurrent connections, frame count and connection lifetime.

Failed or
hung forwarding removes the redirect and allows new connections directly. The
kernel redirect lease expires if the supervisor stops refreshing it, including
when the entire gateway is killed. Allow roughly three seconds for lease expiry;
a new request attempted during detection may still fail. Existing interrupted
streams may fail; the monitor never replays them, and clients must handle the failure.

Each address family has an independent redirect lease. If the host kernel cannot
support a family's redirect, that family remains direct and status reports the
degradation. UDP 443 (including QUIC) stays direct and monitored.

Status distinguishes proxy degradation, collector failure, stale supervisor state
and log persistence failures. Losing the collector does not block traffic. Logs
are observations with possible gaps, not a complete audit ledger: buffer loss,
collector restarts or unavailable storage can lose events. Bounded state eviction
loses correlation and duration context; it does not discard the current event.
No events can be recorded while the entire gateway is dead.
A stopped or dead collector is restarted, and an observation-gap marker remains
visible after recovery. This health check does not prove that every possible
collector stall or missing event can be detected.

A small `awoki-netns` service owns the network connections and published ports;
the monitor and workload share its namespace. This keeps Docker from removing the
network connections when the monitor container dies. Restarting or replacing the
namespace owner can leave dependents in its previous kernel namespace, even if
the owner's container ID stays the same. Status checks the actual namespaces;
use the normal Awoki launcher or
`make opencode-recreate` to keep them together. Failure of the namespace owner or
Docker itself remains a network infrastructure outage, not a proxy fallback case. SSH, Web and Lavish retain their
configured host-loopback ports; Qdrant remains on the internal data network.

The namespace owner has all capabilities dropped and no data mounts. The monitor
receives only its dedicated logs and minimal network/process capabilities. The workload
drops network administration; its existing raw-socket diagnostic capability is
preserved. Existing caller-imposed capability drops are not overridden.
There is no host networking, host firewall change, Docker socket mount or privileged
container. Loop prevention excludes the relay's reserved UID 65532; this is not a
security boundary against a hostile workload.

## Reproduce the tests

Build the image and validate both effective deployment configurations:

```sh
docker build -f Dockerfile.network-monitor -t awoki-network-monitor:local .
make network-monitor-config-check
.harness/bin/network-monitor-test --ipv6 --output-dir /tmp/awoki-monitor-test-new
```

The output directory must be new. The harness creates an internal Docker network
and disposable synthetic servers/clients, generates a temporary certificate, and
writes an exact JSON report plus metadata log snapshots. It does not use provider
keys, public endpoints or the running installation. It checks routing, streaming,
large transfers, raw traffic, privacy canaries, fixed-target health probes and their
visibility, bounded echo resources, relay death/hang, recovery, rotation
and surviving-workload fallback. See the [test harness guide](../.harness/tests/network_monitor_native/README.md)
for exact coverage and explicit skips. Add `--ech-fixture` with the locally compiled
Go test fixture to exercise real accepted ECH, fragmentation, authenticated rejection
and explicit retry on both proxied and direct TLS ports. Without it, the report
explicitly skips real ECH; the opaque-extension test alone is narrower.

The separate `service_checks.py` suite exercises real Qdrant REST/gRPC, the Awoki
MCP server and the installed OpenCode CLI in disposable Compose projects. It
checks concurrent MCP sessions, database restarts and address changes, persistent
data, monitor outages, and matching connection records. It uses synthetic data
and local hash vectors, so it does not assess model or embedding quality. See the
test harness guide for setup and invocation.

The `backup_cycle.py` suite adds full and portable capture/restore, Qdrant and MCP
recall after restart, saved mode and log-history checks, and refusal of unsafe
captures or damaged archives. It uses only private synthetic runtime directories.

The fork revision, archive checksum and base image digests are recorded in
`.harness/runtime-dependencies.lock.json`. Status exposes the built relay version,
source revision and binary checksum. This feature does not migrate the OpenCode
CLI or its continuity plugin to a different major version.
