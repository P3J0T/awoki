# Native network monitor integration tests

Run explicitly after building the production gateway image:

```sh
.harness/bin/network-monitor-test --image awoki-network-monitor:local --output-dir /tmp/awoki-netmon-report
```

Add `--ipv6` to require both IPv4 and IPv6 in the same isolated run. It creates a
unique private IPv6 subnet and tests both families' HTTP/TLS, direct protocols,
metadata, byte counters, relay failure/recovery, degraded startup, and surviving
workload traffic after whole-gateway death. An unavailable requested IPv6 setup
fails visibly. Without that flag, IPv6 is recorded as unexercised.

The output directory must be new. The driver produces `report.json`, individual
client results with source ports, and gateway log snapshots. Any failed assertion,
missing required event, setup failure, or cleanup failure exits nonzero. Unsupported
real ECH sessions are explicit skips unless `--ech-fixture` is supplied, never
passing checks merely because an opaque extension was delivered.

Startup notices an exited fixture or gateway immediately. Before cleanup after a
failure, bounded stdout/stderr and allowlisted container state are saved for each
owned container. The snapshots exclude environment variables and private TLS files.

The driver requires local Docker and OpenSSL. It never builds or pulls an image.
Every container uses the supplied production image, with its entrypoint overridden
for the Python fixtures or an explicitly supplied compiled Go ECH fixture. The gateway runs its real supervisor, sing-box relay,
iptables policy, conntrack observer, and log writer.

Each run creates a uniquely labeled internal Docker network, fixture backend,
capability-free namespace owner, gateway, and clients. The namespace owner holds
the network endpoints and accounting sysctl; the gateway and clients join it.
Killing the monitor therefore leaves Docker connectivity intact for the kernel
lease test. No ports are published,
no Docker socket or user credential directories are mounted, and no public network
or endpoint is used. Containers are limited to one CPU, 256 MiB (gateway 512 MiB),
and 128 processes. Workload clients drop all capabilities. An ephemeral self-signed
fixture certificate/key is generated locally and removed during cleanup. Only
explicit fixture scripts and synthetic TLS files are copied into newly created
containers before startup; host folder sharing and bind mounts are not required.
Clients receive only the public certificate. Cleanup
checks the exact run label before removing tracked resources; it never prunes.

Coverage includes HTTP 80, certificate-verified TLS 443, redirect/follow, chunked
SSE timing, delayed data, persistent connections, bounded concurrency, large upload
and download checksums, synthetic header/query/cookie privacy canaries, direct HTTP
8080, certificate-verified direct TLS 8443, opaque TCP 22/5432/6379/9000/65535,
UDP 80/123/443/9001/65535 including empty datagrams, DNS over TCP and UDP 53,
ICMP/ICMPv6 echo, fragmented HTTP and TCP half-close behavior, malformed/raw TCP 80,
TLS without SNI, a byte-identical
synthetic ECH-extension ClientHello, controlled refusal, required event metadata and
positive byte counters when the kernel permits accounting, every baseline probe's
observed path, loopback TCP and UDP (including UDP on the reserved TCP control
ports), unknown-host
preservation, killed/hung relay fallback and recovery, interrupted stream errors
without replay, stopped-collector recovery with an explicit observation gap and
continued traffic, actual bounded-log rotation, and new connections from a surviving
workload after the whole gateway receives SIGKILL. A separate production gateway
without NET_ADMIN/NET_RAW joins a separate capability-free namespace owner, must
report degraded direct mode, and must keep new requests working. The UDP 443 echo
checks port/protocol passthrough, not a complete QUIC
session. Existing-stream interruption is exercised over IPv4; both families test
new connections after each failure.
Opaque echo on a common service port does not claim coverage of that application
protocol. ICMP datagram permission denial is an explicit skip; other failures fail.

The driver requests namespace conntrack accounting through Docker. If the kernel
rejects that sysctl, the diagnostic and unexercised byte counters are explicit
skips; traffic and metadata checks still run. If accounting was enabled, missing
positive counters fail the test. Whole-gateway death is the final phase: the
workload exists first, then attempts new connections after the kernel lease
expires, while the observer and relay are both gone and the namespace owner
remains alive. Loss of that network owner is outside the fail-open claim.

The Python ECH probe inserts a framed opaque ECH extension and verifies the backend
saw identical ClientHello bytes. The separate standard-library-only
`ech_fixture.go`, built with pinned Go 1.26.5, establishes real TLS 1.3 ECH sessions.
It checks acceptance at both endpoints, verified certificates, encrypted payload
hashes, a ClientHello fragmented across TLS records, plain TLS for comparison,
authenticated ECH rejection without application data or downgrade, and explicit
retry with the server's offered configuration. The server generates private keys
in memory; clients receive only its public certificate and ECH configuration.
The driver tests TCP 443 through the relay and direct TCP 8443 for both requested
address families, and requires matching monitor events without invented hostnames.
Only the test client inspects its own synthetic ClientHello; the monitor does not.

To build that fixture without downloads, use the already-cached pinned Go image.
The temporary build container has no network or host mounts. Its generated ID
identifies the exact container to remove:

```sh
ech_build=$(docker create --pull=never --network none --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 768m --cpus 2 --pids-limit 128 \
  --entrypoint /bin/sh \
  golang:1.26.5-bookworm@sha256:53eeac89074db483fdf0ab3be1df32bf6e47562263d2d0d6baa7f26acb4957dd \
  -c 'env -i PATH=/usr/local/go/bin:/usr/bin:/bin HOME=/tmp GOCACHE=/tmp/go-cache GOTOOLCHAIN=local GOPROXY=off GO111MODULE=off CGO_ENABLED=0 go build -trimpath -o /tmp/ech-fixture /tmp/ech_fixture.go && /tmp/ech-fixture selftest')
docker cp .harness/tests/network_monitor_native/ech_fixture.go "$ech_build:/tmp/ech_fixture.go"
docker start -a "$ech_build"
docker cp "$ech_build:/tmp/ech-fixture" /tmp/awoki-ech-fixture
docker rm "$ech_build"
.harness/bin/network-monitor-test --ipv6 --ech-fixture /tmp/awoki-ech-fixture \
  --output-dir /tmp/awoki-netmon-ech-report
```

Check the build/selftest succeeded before using the binary. It targets the builder's
Linux architecture; use a matching Docker platform for the gateway.

The separate `compose_smoke.py` suite also opens IPv4 and IPv6 raw ICMP sockets in
the synthetic workload to ensure enabling monitoring preserves existing diagnostic
capabilities through namespace replacement and recovery.

Failure tests cover new connections: interrupted existing streams may drop and are
not replayed. JSON counters describe observed network legs, not application billing
or deduplicated end-to-end bytes.

Health checks also verify that SOCKS and HTTP proxy requests sent to the local
health listener remain echo data and cannot select fixture destinations. Every
client connection must appear in metadata. A separate container with no network
checks echo connection limits, idle/lifetime deadlines and shutdown.

## Real Qdrant, MCP and OpenCode

`service_checks.py` uses the actual Qdrant server and Python client, Awoki MCP
server, standalone MCP launcher and OpenCode CLI. It requires locally cached
`awoki-mcp:latest`, `awoki-opencode-ssh:latest`, `awoki-network-monitor:local` and
`qdrant/qdrant:v1.18.2` images. There are no image pulls or inference calls.

Prepare a disposable source snapshot containing the code under test, excluding
`.env`, runtime state, credentials and ignored files. Keep it outside the checkout.
Build a separate test image from the cached MCP image with this Dockerfile beside
that snapshot (named `source/`):

```dockerfile
FROM awoki-mcp:latest
COPY source/ /testsrc/
WORKDIR /testsrc
CMD ["python3", ".harness/server.py"]
```

Build it with `--network=none` and a separate tag such as
`awoki-netmon-services-test:local`. Do not replace a production image tag. Run both
variants, each with a new output directory:

```sh
python3 .harness/tests/network_monitor_native/service_checks.py \
  --runtime mcp --image awoki-netmon-services-test:local \
  --source-dir /absolute/path/to/source --output-dir /tmp/awoki-services-mcp-new
python3 .harness/tests/network_monitor_native/service_checks.py \
  --runtime opencode --image awoki-netmon-services-test:local \
  --source-dir /absolute/path/to/source --output-dir /tmp/awoki-services-opencode-new
```

The source snapshot and test image must contain the same revision as the host
launcher. Helpers are copied from the current checkout. OpenCode receives the
source snapshot in its disposable container and runs as its regular `op` user.
Only synthetic data and local hash vectors are used. Each project has internal
networks, owned volumes and unique labels. Qdrant has no host port; the host
readiness address is deliberately unusable. OpenCode's fixture publishes only
temporary loopback ports. No live data or host directories are mounted.

Checks cover REST/gRPC CRUD, filters, cross-transport reads, malformed requests,
concurrent calls, exact saved MCP content and caveats, restart persistence,
Qdrant outage/recovery, changed database IPs, and continued MCP/database access
while the monitor is stopped. The standalone variant checks concurrent stdio
clients, clean protocol output and detection/recovery after external namespace
replacement or keeper restart with the same container ID. Compose lifecycle
checks also distinguish a stale monitor from a stale OpenCode workload. The
OpenCode variant runs the real CLI's MCP connection check with
isolated settings and model fetching disabled; it does not run an LLM session.

Connection evidence includes only established sockets owned by the probe process.
Their full address/port tuples must match direct TCP records for Qdrant 6333 and
6334, excluding explicitly marked observer-outage intervals. Healthy phases also
require zero parser, overflow and persistence-loss counters. Every run writes
JSON reports and monitor logs. Cleanup removes only resources carrying its exact
run label; a failed assertion or cleanup exits nonzero.

## Backup and restore cycle

`backup_cycle.py` uses the supported backup CLI, real Qdrant and MCP, and synthetic
project data to exercise full capture, clean restore, restart and recall. Use the
same cached source image prepared above, with a new output directory:

```sh
python3 .harness/tests/network_monitor_native/backup_cycle.py \
  --image awoki-netmon-services-test:local \
  --output-dir /tmp/awoki-backup-cycle-report-new
```

The runtime directories are private temporary directories; `--work-dir` can select
a Docker-accessible parent. Unlike the service suite, this test needs bind mounts
for its own synthetic runtime data, including Qdrant storage, to exercise the
actual host backup paths. It never mounts a live installation. Networks are
internal, images must already be cached, and provider calls are disabled.

Checks include active, paused and one-off container refusal; explicit shutdown;
manual and automatic monitor-log exports; exact saved-mode/history restoration;
Qdrant vectors and saved MCP content after restart; overwrite and corruption
refusal; and portable restore with automatic lexical rebuilding in a separate
container with no network. Restored historical logs remain files; the restarted
monitor uses a fresh active volume. The portable restore writes into a bind mount,
exercising publication when its staging directory is on a different filesystem.

Reports, archives and synthetic runtime data are retained for inspection. Normal
completion, failures, SIGINT and SIGTERM clean only Docker resources carrying the
exact test-run label. SIGKILL or host loss cannot execute cleanup. A failed check
or cleanup makes the command fail; the report records the runtime directory paths.
