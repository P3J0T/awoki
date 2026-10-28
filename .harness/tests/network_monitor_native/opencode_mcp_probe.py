"""Use the actual OpenCode CLI to connect to one disposable local Awoki MCP.

The driver must run this as the ordinary op user in an isolated test container.
No model is configured or invoked. All configuration/state lives in a temporary
directory, and both CLI and MCP environments are explicit credential-free lists.
Only status evidence and byte counts, never arbitrary CLI output, are reported.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

from mcp_probes import MCPProbes


PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_OUTPUT = 128 * 1024
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class ProbeFailure(Exception):
    """Static diagnostics only; subprocess output must not become an error."""


def require(condition, code):
    if not condition:
        raise ProbeFailure(code)


def connected_line(output):
    lines = ANSI.sub("", output).splitlines()
    matches = [line for line in lines if re.search(r"\bawoki\s+connected\b", line, re.IGNORECASE)]
    require(len(matches) == 1, "actual_cli_did_not_report_awoki_connected")
    require(not re.search(r"\b(?:not|failed|disabled|disconnected|error)\b", matches[0], re.IGNORECASE),
            "contradictory_awoki_connection_status")
    # Other MCP endpoints cannot be added through a hidden inherited config.
    counts = re.findall(r"\b(\d+)\s+(?:MCP\s+)?server(?:\(s\)|s)?\b", "\n".join(lines), re.IGNORECASE)
    require(counts and set(counts) == {"1"}, "cli_did_not_confirm_exactly_one_mcp_server")
    return {"server": "awoki", "observed_status": "connected", "listed_server_count": 1}


def kill_owned_group(process):
    # start_new_session makes this an isolated process group containing only
    # the CLI and children it started. Clean it even after a timeout or exit.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    time.sleep(0.05)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def command(argv, env, cwd, deadline):
    remaining = deadline - time.monotonic()
    require(remaining > 0, "overall_cli_deadline_exceeded")
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                   cwd=cwd, env=env, start_new_session=True)
        try:
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise ProbeFailure("actual_cli_deadline_exceeded") from None
        finally:
            kill_owned_group(process)
            process.wait(timeout=2)
        stdout.seek(0)
        stderr.seek(0)
        out = stdout.read(MAX_OUTPUT + 1)
        err = stderr.read(MAX_OUTPUT + 1)
        require(len(out) <= MAX_OUTPUT and len(err) <= MAX_OUTPUT, "cli_output_exceeded_bound")
        require(process.returncode == 0, "actual_cli_nonzero_exit")
        return out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def execute(args, temporary):
    root = Path(temporary)
    require(os.geteuid() != 0, "probe_must_run_as_unprivileged_op_user")
    source = args.source_root.resolve()
    require((source / ".harness/server.py").is_file(), "actual_awoki_server_missing")
    cli = shutil.which("opencode", path=PATH)
    require(bool(cli), "actual_opencode_cli_missing")
    directories = {name: root / name for name in (
        "home", "config", "data", "cache", "state", "work", "runtime", "awoki-state")}
    for path in directories.values():
        path.mkdir(mode=0o700)
    state = directories["awoki-state"]
    (state / ".harness").mkdir()
    (state / ".harness/manifest.json").write_text(json.dumps({
        "harness_version": "synthetic-opencode-netmon-probe", "active_project_id": "__auto__",
    }))
    mcp_args = argparse.Namespace(source_root=source, qdrant_url=None)
    server = MCPProbes(mcp_args, state).server_parameters()
    config = {
        "autoupdate": False,
        "share": "disabled",
        "plugin": [],
        "instructions": [],
        "provider": {},
        "mcp": {"awoki": {
            "type": "local", "command": [server.command, *server.args],
            "cwd": server.cwd, "enabled": True, "timeout": 20000,
        }},
    }
    config_path = directories["config"] / "opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = {
        "PATH": PATH, "HOME": str(directories["home"]), "USER": "op", "LOGNAME": "op",
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1", "CI": "1",
        "XDG_CONFIG_HOME": str(directories["config"]), "XDG_DATA_HOME": str(directories["data"]),
        "XDG_CACHE_HOME": str(directories["cache"]), "XDG_STATE_HOME": str(directories["state"]),
        "XDG_RUNTIME_DIR": str(directories["runtime"]),
        "OPENCODE_CONFIG": str(config_path), "OPENCODE_CONFIG_DIR": str(directories["config"]),
        "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "OPENCODE_DISABLE_SHARE": "1",
        "DO_NOT_TRACK": "1",
    }
    deadline = time.monotonic() + args.timeout
    version_out, version_err = command([cli, "--version"], env, str(directories["work"]), deadline)
    version = ANSI.sub("", version_out).strip()
    require(bool(re.fullmatch(r"\d+\.\d+\.\d+(?:[-+.][A-Za-z0-9.-]+)?", version)),
            "actual_cli_version_not_recognized")
    output, errors = command([cli, "mcp", "list"], env, str(directories["work"]), deadline)
    evidence = connected_line(output + "\n" + errors)
    require(not (directories["home"] / ".config/opencode/auth.json").exists(),
            "unexpected_cli_auth_file_created")
    evidence.update({"cli_version": version, "cli_stdout_bytes": len(output.encode()),
                     "cli_stderr_bytes": len(errors.encode()), "version_stderr_bytes": len(version_err.encode()),
                     "unprivileged_uid": os.geteuid(), "single_local_mcp": True,
                     "clean_temporary_home_config_and_cwd": True, "actual_server_source_selected": True})
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()
    if not 10 <= args.timeout <= 60:
        parser.error("timeout must be between ten and sixty seconds")
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="awoki-opencode-mcp-netmon-") as temporary:
            details = execute(args, temporary)
        check = {"name": "actual_opencode_cli_connects_awoki_mcp", "status": "passed", "details": details}
    except ProbeFailure as exc:
        check = {"name": "actual_opencode_cli_connects_awoki_mcp", "status": "failed", "error": str(exc)}
    except Exception as exc:
        check = {"name": "actual_opencode_cli_connects_awoki_mcp", "status": "failed", "error": type(exc).__name__}
    check["duration_seconds"] = round(time.monotonic() - started, 3)
    report = {"phase": "actual-opencode-cli-mcp", "checks": [check], "provider_calls_requested": False,
              "disposable_state": True, "model_configured": False, "plugins_configured": False}
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if check["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
