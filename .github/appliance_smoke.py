#!/usr/bin/env python3
"""Disposable hosted-runner install/recreate smoke; only fixed, redacted diagnostics."""
from __future__ import annotations

import base64
from collections import deque
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from typing import cast
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / ".harness/bin/awoki-compose"
VERSION = "2.4.1"
SERVICE = "awoki-opencode-ssh"
PORT = 4096
URL = f"http://127.0.0.1:{PORT}"


class Failure(Exception):
    def __init__(self, code: str, category: str = "none") -> None:
        self.code, self.category = code, category
        super().__init__(code)


def require(condition: bool, code: str) -> None:
    if not condition:
        raise Failure(code)


def build_category(tail: bytes) -> str:
    """Categorize private subprocess output without ever disclosing it."""
    text = tail.decode("utf-8", "replace").lower()
    if any(word in text for word in ("no matching manifest", "manifest unknown", "pull access denied")):
        return "base_image_unavailable"
    if any(word in text for word in ("enospc", "no space left on device")):
        return "runner_disk_exhausted"
    if any(word in text for word in ("eai_again", "temporary failure in name resolution", "network is unreachable")):
        return "dependency_network"
    if any(word in text for word in ("npm err", "npm error", "404 not found")):
        return "npm_dependency"
    if any(word in text for word in ("failed to solve", "error: failed to build", "error building")):
        return "docker_build"
    return "unclassified"


def command(argv: list[str], env: dict[str, str], stage: str, timeout: int = 30) -> bytes:
    """Drain child output into a bounded in-memory tail, never into CI logs."""
    tail: deque[bytes] = deque(maxlen=128)
    try:
        proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
        assert proc.stdout is not None
        def drain() -> None:
            while chunk := proc.stdout.read(2048):
                tail.append(chunk)
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            raise Failure(stage + "_timeout") from None
        finally:
            reader.join(timeout=10)
            proc.stdout.close()
        output = b"".join(tail)
        if proc.returncode:
            category = build_category(output) if stage in {"install", "recreate"} else "none"
            raise Failure(stage + "_failed", category)
        return output
    except OSError:
        raise Failure(stage + "_unavailable") from None


def json_command(argv: list[str], env: dict[str, str], stage: str) -> dict:
    try:
        value = json.loads(command(argv, env, stage, 30))
        require(isinstance(value, dict), stage + "_invalid")
        return value
    except (ValueError, UnicodeDecodeError):
        raise Failure(stage + "_invalid") from None


def api(path: str, password: str | None, method: str = "GET", body: dict | None = None) -> tuple[int, object]:
    headers = {"Accept": "application/json"}
    if password is not None:
        token = base64.b64encode(("opencode:" + password).encode()).decode()
        headers["Authorization"] = "Basic " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=6) as response:
            raw = response.read(65537)
            code = response.status
    except urllib.error.HTTPError as error:
        code = error.code
        raw = error.read(65537)
        error.close()
    except (OSError, ValueError):
        raise Failure("api_unavailable") from None
    require(not 300 <= code < 400, "api_redirect_denied")
    require(len(raw) <= 65536, "api_oversized")
    try:
        return code, json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        raise Failure("api_invalid_json") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_health(password: str) -> None:
    for invalid in (None, password + ".invalid-" + secrets.token_hex(8)):
        status, _ = api("/api/info", invalid)
        require(status == 401, "auth_denial_failed")
    status, info = api("/api/info", password)
    require(status == 200 and isinstance(info, dict) and info.get("version") == VERSION
            and type(info.get("pid")) is int and info["pid"] > 0, "health_or_version_failed")


def session(response: object, title: str, expected_id: str | None = None) -> str:
    require(isinstance(response, dict) and isinstance(response.get("data"), dict), "session_shape_failed")
    data = response["data"]
    assert isinstance(data, dict)
    sid = data.get("id")
    require(isinstance(sid, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{8,128}", sid)), "session_id_failed")
    require(data.get("title") == title, "session_title_failed")
    if expected_id is not None:
        require(sid == expected_id, "session_persistence_failed")
    return cast(str, sid)


def container_id(env: dict[str, str], service: str = SERVICE) -> str:
    output = command([str(COMPOSE), "-f", "docker-compose.opencode.yml", "ps", "-q", service],
                     env, "container_lookup").decode().strip()
    require(bool(re.fullmatch(r"[0-9a-f]{64}", output)), "container_identity_failed")
    inspect = json_command(["docker", "inspect", "--format", "{{json .}}", output], env, "container_inspect")
    require(inspect.get("State", {}).get("Status") == "running", "container_not_running")
    mounts = inspect.get("Mounts", [])
    if service == SERVICE:
        require(any(m.get("Destination") == "/home/op/.local/share/opencode"
                    and m.get("Source") == str(ROOT / ".opencode-state/share") for m in mounts),
                "persistent_session_mount_missing")
    require(not any(m.get("Destination") == "/var/run/docker.sock" for m in mounts), "socket_mount_present")
    return output


def check_fixture_config(directory: str, password: str) -> None:
    query = "?" + urllib.parse.urlencode({"location[directory]": directory})
    deadline = time.monotonic() + 30
    expected = {"awoki", "burp"}
    while True:
        status, response = api("/api/mcp" + query, password)
        if status != 200 or not isinstance(response, dict):
            raise Failure("fixture_mcp_shape")
        location = response.get("location")
        require(isinstance(location, dict) and location.get("directory") == directory,
                "fixture_mcp_location")
        entries = response.get("data")
        if not isinstance(entries, list):
            raise Failure("fixture_mcp_shape")
        if not entries:
            if time.monotonic() >= deadline:
                raise Failure("fixture_mcp_empty_timeout")
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            continue
        names: set[str] = set()
        for entry in entries:
            require(isinstance(entry, dict) and isinstance(entry.get("name"), str)
                    and isinstance(entry.get("status"), dict)
                    and isinstance(entry["status"].get("status"), str), "fixture_mcp_shape")
            name = entry["name"]
            require(name not in names, "fixture_mcp_shape")
            names.add(name)
            require(name in expected, "fixture_mcp_extra")
            require(entry["status"] == {"status": "disabled"}, "fixture_mcp_active")
        require(names == expected, "fixture_mcp_missing")
        return


def main() -> int:
    stage = "prerequisite"
    project = "awokismoke" + secrets.token_hex(6)
    fixture_name = "smoke-" + secrets.token_hex(8)
    fixture = ROOT / "workspace" / fixture_name
    # No inherited credentials, provider settings, proxies or GitHub token reach
    # the installer, Docker build or local API. Docker uses the runner's socket only.
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
           "HOME": os.environ["HOME"], "LANG": "C.UTF-8", "CI": "1",
           "AWOKI_COMPOSE_PROJECT_NAME": project, "AWOKI_NETWORK_MONITOR": "0",
           "AWOKI_OPENCODE_WEB_ENABLED": "1", "OPENCODE_INSTALL_MODE": "safe",
           "OPENCODE_SAFE_VERSION": VERSION, "DOCKER_CONFIG": str(ROOT / ".github" / "nonexistent-docker-config")}
    owned = False
    failed: Failure | None = None
    try:
        require(not (ROOT / ".env").exists(), "not_fresh_checkout")
        require(not (ROOT / ".harness/state/layout_initialized.json").exists(), "not_fresh_layout")
        require(command([str(COMPOSE), "--monitor-enabled"], env, "monitor_setting").strip() == b"0",
                "monitor_not_off")
        stage = "fixture"
        fixture.mkdir(parents=True, exist_ok=False)
        # Directory-scoped native OpenCode configuration, never a project-default edit.
        # No prompts, inference, model setup, MCP, remote provider or Burp client.
        (fixture / "opencode.json").write_text(json.dumps({
            "update": "disable", "share": "disabled", "automations": False,
            "warming": False, "snapshots": False,
            "mcp": {
                "burp": {"type": "remote", "url": "http://127.0.0.1:1", "enabled": False},
                "awoki": {"type": "local", "command": ["/usr/bin/false"], "enabled": False},
            },
        }), encoding="utf-8")
        stage = "compose_contract"
        model = json_command([str(COMPOSE), "-f", "docker-compose.opencode.yml", "config", "--format", "json"],
                             env, "compose_contract")
        services = model.get("services", {})
        require(set(services) == {"qdrant", SERVICE}, "optional_service_present")
        for service in services.values():
            for port in service.get("ports", []):
                require(port.get("host_ip") == "127.0.0.1", "non_loopback_port")
            for mount in service.get("volumes", []):
                require(mount.get("target") != "/var/run/docker.sock", "socket_mount_present")
        stage = "install"
        owned = True
        print("smoke_stage=install", flush=True)
        command(["./install-awoki.sh", "--non-interactive"], env, stage, 4200)
        require((ROOT / ".opencode-state/web-auth/password").is_file(), "auth_file_missing")
        password = (ROOT / ".opencode-state/web-auth/password").read_text(encoding="utf-8")
        require(bool(password) and "\n" not in password and "\r" not in password, "auth_file_invalid")
        stage = "before_recreate"
        first = container_id(env)
        qdrant_before = container_id(env, "qdrant")
        check_health(password)
        directory = "/awoki/workspace/" + fixture_name
        check_fixture_config(directory, password)
        title = "Appliance smoke " + secrets.token_hex(12)
        status, created = api("/api/session", password, "POST",
                              {"title": title, "location": {"directory": directory}})
        require(status in (200, 201), "session_create_failed")
        sid = session(created, title)
        status, existing = api("/api/session/" + sid, password)
        require(status == 200, "session_read_failed")
        session(existing, title, sid)
        stage = "recreate"
        print("smoke_stage=recreate", flush=True)
        command([str(ROOT / ".harness/bin/recreate-opencode-runtime"), "--opencode-safe", VERSION],
                env, stage, 2400)
        stage = "after_recreate"
        second = container_id(env)
        require(first != second, "container_not_recreated")
        require(qdrant_before == container_id(env, "qdrant"), "qdrant_was_recreated")
        check_health(password)
        check_fixture_config(directory, password)
        status, recovered = api("/api/session/" + sid, password)
        require(status == 200, "session_read_after_recreate_failed")
        session(recovered, title, sid)
        print("smoke_result=pass install=real version=2.4.1 auth=denied_and_accepted "
              "recreate=new_container session=id_and_title_preserved")
    except Failure as error:
        failed = error
    except (OSError, ValueError, KeyError, TypeError):
        failed = Failure(stage + "_unexpected")
    finally:
        if owned:
            try:
                command([str(COMPOSE), "-f", "docker-compose.opencode.yml", "down", "--volumes"],
                        env, "cleanup", 120)
            except Failure:
                if failed is None:
                    failed = Failure("cleanup_failed")
                else:
                    print("smoke_cleanup=failed")
        # The runner is disposable; avoid deleting files chowned by the appliance.
    if failed is not None:
        print(f"smoke_result=fail stage={stage} reason={failed.code} category={failed.category}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
