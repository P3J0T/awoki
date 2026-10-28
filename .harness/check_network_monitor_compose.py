#!/usr/bin/env python3
"""Validate effective `awoki-compose config --format json` without printing it.

This checks deployment wiring, not runtime interception or fail-open behavior.
The caller may pipe secret-bearing Compose output here; diagnostics never echo it.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def validate_model(model: dict[str, Any], workload: str) -> None:
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    services = model.get("services", {})
    require(workload in services and "awoki-netmon" in services and "awoki-netns" in services, "keeper, monitor and workload services are required")
    app = services[workload]
    gateway = services["awoki-netmon"]
    keeper = services["awoki-netns"]
    require(app.get("network_mode") == "service:awoki-netns", "workload must share the independent keeper namespace")
    require(not app.get("networks"), "workload must not have independent networks")
    require(not app.get("ports"), "workload ports must belong to the namespace owner")
    require(not app.get("extra_hosts"), "shared-namespace workload must not override owner host mappings")
    # Preserve Docker's existing NET_RAW default for diagnostic traffic. A
    # stricter base cap_drop remains valid; the monitor must not restore it.
    require("NET_ADMIN" in app.get("cap_drop", []), "workload must drop network administration capabilities")
    require(not app.get("cap_add") and not app.get("privileged") and not app.get("devices"), "workload must not gain network privileges or devices")
    require(set(keeper.get("networks", {})) == {"awoki-data", "awoki-egress"}, "keeper must own the existing data and egress attachments")
    require(not keeper.get("network_mode") and not keeper.get("privileged") and not keeper.get("devices"), "keeper must own an unprivileged namespace without host devices")
    require(set(keeper.get("cap_drop", [])) == {"ALL"} and not keeper.get("cap_add"), "keeper must drop every capability")
    require(not keeper.get("volumes"), "keeper must not mount application data or monitor logs")
    require(keeper.get("command") == ["python3", "-c", "import signal, sys; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); signal.pause()"], "keeper must run only the idle namespace lifetime process")
    require("no-new-privileges:true" in keeper.get("security_opt", []), "keeper must prohibit privilege escalation")
    require(str(keeper.get("sysctls", {}).get("net.netfilter.nf_conntrack_acct")) == "1", "keeper must enable namespace connection byte accounting")
    require(gateway.get("network_mode") == "service:awoki-netns", "monitor must share the independent keeper namespace")
    require(not gateway.get("networks") and not gateway.get("ports") and not gateway.get("extra_hosts") and not gateway.get("sysctls"), "monitor must not own network attachments, publications or namespace settings")
    require(not gateway.get("privileged"), "monitor must not be privileged")
    require(not gateway.get("devices"), "redirect monitor does not require host devices")
    require(set(gateway.get("cap_drop", [])) == {"ALL"}, "monitor must start with all capabilities dropped")
    require(set(gateway.get("cap_add", [])) == {"NET_ADMIN", "NET_RAW", "SETUID", "SETGID", "KILL"}, "unexpected monitor capability set")
    require("no-new-privileges:true" in gateway.get("security_opt", []), "monitor must prohibit privilege escalation")
    logging = gateway.get("logging", {})
    require(logging.get("driver") == "json-file" and logging.get("options") == {"max-size": "10m", "max-file": "3"}, "monitor Docker logs must have bounded rotation")
    require(gateway.get("healthcheck", {}).get("test") == ["CMD", "python3", "/opt/awoki-netmon/gateway.py", "health"], "monitor health must use the explicit runtime contract")
    depends = app.get("depends_on", {}).get("awoki-netmon", {})
    require(depends.get("condition") == "service_healthy", "workload must wait for monitor readiness")
    require(depends.get("restart") is True, "explicit monitor replacement must restart its dependent workload")
    for service in (app, gateway):
        dependency = service.get("depends_on", {}).get("awoki-netns", {})
        require(dependency.get("condition") == "service_started" and dependency.get("restart") is True, "workload and monitor must depend on the namespace keeper")
    expected_label = "opencode" if workload == "awoki-opencode-ssh" else "mcp"
    require(gateway.get("environment", {}).get("AWOKI_NETMON_WORKLOAD") == expected_label, "incorrect monitor workload identity")
    require(gateway.get("labels", {}).get("io.awoki.network_monitor.workload") == expected_label, "monitor namespace owner must identify its runtime variant")
    require(keeper.get("labels", {}).get("io.awoki.network_monitor.workload") == expected_label, "keeper must identify its runtime variant")
    volumes = gateway.get("volumes", [])
    require(len(volumes) == 1 and volumes[0].get("type") == "volume" and volumes[0].get("target") == "/var/log/awoki-network-monitor", "monitor must mount only its dedicated log volume")
    log_volume = volumes[0].get("source")
    for name, service in services.items():
        if name == "awoki-netmon":
            continue
        require(not any(v.get("source") == log_volume for v in service.get("volumes", [])), "monitor log volume must not be shared with workloads")
    require(model.get("networks", {}).get("awoki-data", {}).get("internal") is True, "Qdrant data network must remain internal")
    require(set(services.get("qdrant", {}).get("networks", {})) == {"awoki-data"}, "Qdrant must remain on the data network only")
    ports = keeper.get("ports", [])
    if workload == "awoki-opencode-ssh":
        require(len(ports) == 3 and any(str(p.get("target")) == "22" for p in ports), "namespace owner must publish SSH, Web and Lavish")
        require(all(p.get("host_ip") == "127.0.0.1" for p in ports), "application ports must remain host-loopback-only")
        require(any("host.docker.internal" in str(host) for host in keeper.get("extra_hosts", [])), "namespace owner must retain the Burp host alias")
    else:
        require(not ports, "stdio MCP monitor must not publish application ports")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", required=True, choices=["awoki-mcp", "awoki-opencode-ssh"])
    args = parser.parse_args()
    try:
        validate_model(json.load(sys.stdin), args.workload)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        # JSON parser errors can include source fragments; never print them.
        detail = "invalid Compose JSON" if isinstance(exc, json.JSONDecodeError) else str(exc)
        print(f"[awoki] monitor Compose validation failed: {detail}", file=sys.stderr)
        return 2
    print("awoki_network_monitor_compose=ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
