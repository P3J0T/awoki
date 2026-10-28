"""Export stopped monitor log volumes to private, non-overwriting host history.

This captures retained activity files, never runtime state or a live volume.
Restore treats the result as historical files; it must not populate the active
monitor volume. SHA-256 detects changes, but does not authenticate the history.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid


IMAGE = "awoki-network-monitor:local"
VOLUME_ROLE = "awoki_network_monitor_logs"
EXPORT_LABEL = "io.awoki.network_monitor.archive_export"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_WIRE_BYTES = MAX_TOTAL_BYTES + 128 * 1024
ALLOWED_FILES = frozenset(
    name + suffix for name in ("activity.log", "activity.jsonl")
    for suffix in ("", ".1", ".2", ".3")
)
COMPOSE_FILES = {"mcp": "docker-compose.yml", "opencode": "docker-compose.opencode.yml"}


class NetworkArchiveError(ValueError):
    pass


NetworkMonitorArchiveError = NetworkArchiveError

# Trusted code only; no volume contents are imported or executed. An optional
# argv path allows hermetic unit tests to use the exact same collector.
HELPER_SOURCE = r'''
import os, pathlib, stat, sys, tarfile
root = pathlib.Path(sys.argv[1])
allowed = {n+s for n in ('activity.log', 'activity.jsonl') for s in ('', '.1', '.2', '.3')}
limit = 2 * 1024 * 1024
def inventory():
    result = {}
    for path in root.iterdir():
        info = path.lstat()
        if path.name not in allowed or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('unsupported log entry')
        result[path.name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if sum(row[2] for row in result.values()) > 16 * 1024 * 1024:
        raise ValueError('log volume exceeds export bound')
    return result
try:
    before = inventory()
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|', format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(before):
            fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as handle:
                info = os.fstat(handle.fileno())
                identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if not stat.S_ISREG(info.st_mode) or identity != before[name]:
                    raise ValueError('log entry changed')
                member = tarfile.TarInfo(name)
                member.size, member.mode, member.mtime = info.st_size, 0o600, int(info.st_mtime)
                archive.addfile(member, handle)
    if inventory() != before:
        raise ValueError('log volume changed during capture')
except Exception:
    print('monitor log capture rejected an unsupported or changing volume', file=sys.stderr)
    raise SystemExit(2)
'''


def _environment(root: Path) -> dict[str, str]:
    allowed = {"PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
               "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_CONFIG_HOME",
               "AWOKI_COMPOSE_PROJECT_NAME", "COMPOSE_PROJECT_NAME"}
    env = {key: value for key, value in os.environ.items() if key in allowed}
    env.update(AWOKI_ROOT=str(root), AWOKI_NETWORK_MONITOR="0")
    return env


def _run(command: list[str], *, root: Path, env: dict[str, str]) -> str:
    try:
        result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        # Compose configuration and Docker diagnostics may contain environment
        # values. Never include captured output or arbitrary exception text.
        raise NetworkArchiveError("could not verify Docker state for monitor log export") from exc
    return result.stdout


def _json(command: list[str], *, root: Path, env: dict[str, str]):
    try:
        return json.loads(_run(command, root=root, env=env))
    except (ValueError, TypeError) as exc:
        if isinstance(exc, NetworkArchiveError):
            raise
        raise NetworkArchiveError("invalid Docker metadata during monitor log export") from exc


def _one_inspection(command: list[str], *, root: Path, env: dict[str, str]) -> dict:
    values = _json(command, root=root, env=env)
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
        raise NetworkArchiveError("ambiguous Docker identity during monitor log export")
    return values[0]


def _volume(name: str, project: str, *, root: Path, env: dict[str, str]) -> dict:
    info = _one_inspection(["docker", "volume", "inspect", name], root=root, env=env)
    labels = info.get("Labels") or {}
    if (info.get("Name") != name or labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.volume") != VOLUME_ROLE):
        raise NetworkArchiveError("monitor volume ownership could not be verified")
    return info


def _stopped(name: str, *, root: Path, env: dict[str, str]) -> None:
    identities = _run(["docker", "ps", "-aq", "--filter", "volume=" + name], root=root, env=env).split()
    for identity in identities:
        info = _one_inspection(["docker", "inspect", identity], root=root, env=env)
        if not any(mount.get("Type") == "volume" and mount.get("Name") == name
                   for mount in info.get("Mounts", [])):
            raise NetworkArchiveError("could not verify a monitor volume attachment")
        if info.get("State", {}).get("Status") not in {"exited", "dead"}:
            raise NetworkArchiveError("stop every container using the monitor log volume before exporting it")


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(path.lstat().st_mode) or path.is_symlink():
            raise NetworkArchiveError("monitor archive destination must be a real directory, not a symlink")
        os.chmod(path, 0o700, follow_symlinks=False)
    except NetworkArchiveError:
        raise
    except OSError as exc:
        raise NetworkArchiveError("cannot create the private monitor archive destination") from exc


def _stream_capture(identity: str, destination: Path, *, root: Path, env: dict[str, str]) -> None:
    process = None
    try:
        process = subprocess.Popen(["docker", "start", "--attach", identity], cwd=root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 30
        total = errors = 0
        with destination.open("xb") as output, selectors.DefaultSelector() as selector:
            os.chmod(destination, 0o600)
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NetworkArchiveError("monitor log export exceeded its capture deadline")
                for key, _ in selector.select(min(1.0, remaining)):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                    elif key.data == "stdout":
                        total += len(data)
                        if total > MAX_WIRE_BYTES:
                            raise NetworkArchiveError("monitor log export exceeded its transfer bound")
                        output.write(data)
                    else:
                        errors += len(data)
                        if errors > 65536:
                            raise NetworkArchiveError("monitor log export produced excessive diagnostics")
            if process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                raise NetworkArchiveError("monitor log export rejected an unsupported or changing volume")
    except NetworkArchiveError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetworkArchiveError("could not capture monitor activity files") from exc
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def _extract_capture(archive: Path, destination: Path) -> list[dict]:
    files, names, total = [], set(), 0
    try:
        with tarfile.open(archive, mode="r:") as source:
            for member in source:
                if (member.name not in ALLOWED_FILES or member.name in names
                        or member.type != tarfile.REGTYPE or member.pax_headers
                        or member.sparse is not None or not 0 <= member.size <= MAX_FILE_BYTES):
                    raise NetworkArchiveError("monitor log archive contains unsupported entries")
                names.add(member.name)
                total += member.size
                if total > MAX_TOTAL_BYTES:
                    raise NetworkArchiveError("monitor log archive exceeds its size bound")
                handle = source.extractfile(member)
                if handle is None:
                    raise NetworkArchiveError("monitor log archive entry is unreadable")
                digest, count = hashlib.sha256(), 0
                with handle, (destination / member.name).open("xb") as output:
                    os.chmod(destination / member.name, 0o600)
                    while data := handle.read(65536):
                        count += len(data)
                        digest.update(data)
                        output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                if count != member.size:
                    raise NetworkArchiveError("monitor log archive entry was truncated")
                files.append({"name": member.name, "bytes": count, "sha256": digest.hexdigest()})
    except NetworkArchiveError:
        raise
    except (OSError, tarfile.TarError, ValueError) as exc:
        raise NetworkArchiveError("invalid monitor log archive") from exc
    return sorted(files, key=lambda row: row["name"])


def _remove_helper(identity: str, token: str, *, root: Path, env: dict[str, str]) -> None:
    info = _one_inspection(["docker", "inspect", identity], root=root, env=env)
    if (info.get("Id") != identity or
            info.get("Config", {}).get("Labels", {}).get(EXPORT_LABEL) != token):
        raise NetworkArchiveError("refusing to remove an unverified monitor export helper")
    _run(["docker", "rm", "-f", identity], root=root, env=env)


def _remove_unknown_helper(name: str, token: str, *, root: Path, env: dict[str, str]) -> None:
    # A create timeout or interrupted stdout can leave a container even though
    # the CLI never returned its ID. Recover only this invocation's exact name
    # and random ownership label; never remove by a broad project/image filter.
    identities = _run(["docker", "ps", "-aq", "--filter", "name=^/" + name + "$",
                       "--filter", "label=" + EXPORT_LABEL + "=" + token], root=root, env=env).split()
    if len(identities) > 1:
        raise NetworkArchiveError("ambiguous monitor export helper cleanup")
    for identity in identities:
        info = _one_inspection(["docker", "inspect", identity], root=root, env=env)
        if info.get("Name") != "/" + name:
            raise NetworkArchiveError("refusing to remove an unverified monitor export helper")
        _remove_helper(info.get("Id", ""), token, root=root, env=env)


def _export_volume(name: str, project: str, image_id: str, histories: Path, *, root: Path,
                   env: dict[str, str]) -> dict:
    _volume(name, project, root=root, env=env)
    _stopped(name, root=root, env=env)
    token = uuid.uuid4().hex
    now = dt.datetime.now(dt.timezone.utc)
    slug = now.strftime("%Y%m%dT%H%M%SZ") + "-" + token + "-" + project
    final = histories / slug
    helper_name = "awoki-log-export-" + token
    helper = None
    # Uncommitted bytes stay outside the archives payload. A killed process can
    # leave private scratch here, but cannot turn it into restored log history.
    with tempfile.TemporaryDirectory(prefix=".export-", dir=histories.parent) as temporary:
        stage = Path(temporary)
        command = ["docker", "create", "--pull", "never", "--name", helper_name,
                   "--label", EXPORT_LABEL + "=" + token, "--network", "none",
                   "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                   "--pids-limit", "32", "--memory", "128m", "--cpus", "1",
                   "--mount", "type=volume,src=" + name + ",dst=/logs,readonly",
                   "--entrypoint", "/usr/bin/env", image_id,
                   "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "python3", "-c", HELPER_SOURCE, "/logs"]
        try:
            helper = _run(command, root=root, env=env).strip()
            if not re.fullmatch(r"[a-f0-9]{64}", helper):
                raise NetworkArchiveError("invalid monitor export helper identity")
            _stream_capture(helper, stage / "capture.tar", root=root, env=env)
        finally:
            if helper and re.fullmatch(r"[a-f0-9]{64}", helper):
                _remove_helper(helper, token, root=root, env=env)
            else:
                _remove_unknown_helper(helper_name, token, root=root, env=env)
        # Confirm quiescence again before accepting the snapshot. The helper
        # also rejects source entry changes while its file descriptors are open.
        _volume(name, project, root=root, env=env)
        _stopped(name, root=root, env=env)
        content = stage / "history"
        content.mkdir(mode=0o700)
        files = _extract_capture(stage / "capture.tar", content)
        manifest = {
            "format": "awoki-network-monitor-log-history", "schema_version": 1,
            "created_at_utc": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "status": "exported", "compose_project": project, "source_volume": name,
            "export_image_id": image_id, "source_quiescence": "checked_before_and_after",
            "file_count": len(files), "total_bytes": sum(row["bytes"] for row in files), "files": files,
            "scope": "retained activity logs only; rotated-away history is unavailable",
            "restore": "historical files only; never populate the active monitor volume",
            "integrity": "SHA-256 checks changes, not authenticity or completeness of observation",
        }
        with (content / "manifest.json").open("x", encoding="utf-8") as output:
            os.chmod(content / "manifest.json", 0o600)
            json.dump(manifest, output, sort_keys=True, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        # CLI export/full backup hold the same maintenance lock. Private parent,
        # UUID names and explicit collision refusal prevent ordinary overwrites;
        # one same-filesystem rename publishes the complete verified snapshot.
        if os.path.lexists(final):
            raise NetworkArchiveError("monitor log history destination already exists")
        os.rename(content, final)
    return {"directory": str(final), "file_count": len(files), "total_bytes": manifest["total_bytes"],
            "compose_project": project, "source_volume": name, "created_at_utc": manifest["created_at_utc"]}


def export_logs(root: Path, *, runtime: str | None = None) -> dict:
    """Capture retained logs for exact configured Compose project(s), offline.

    No Docker/Compose files/matching volumes is an ordinary absent result.
    An available but failing Docker/query/export is an error, never absence.
    The CLI/full-backup caller holds the shared maintenance lock while invoking
    this function; runtime export staging is outside the saved-history payload.
    """
    try:
        return _export_logs(root, runtime=runtime)
    except OSError as exc:
        # Callers share one concise error contract. Filesystem diagnostics can
        # include private paths or contents, so do not expose exception text.
        raise NetworkArchiveError("filesystem operation failed during monitor log export") from exc


def _export_logs(root: Path, *, runtime: str | None = None) -> dict:
    if runtime is not None and runtime not in COMPOSE_FILES:
        raise NetworkArchiveError("runtime must be mcp or opencode")
    root = Path(root).resolve()
    chosen = [COMPOSE_FILES[runtime]] if runtime else list(COMPOSE_FILES.values())
    compose_files = [root / name for name in chosen if (root / name).is_file()]
    if not compose_files:
        return {"status": "absent", "reason": "no_compose_files", "exports": []}
    if shutil.which("docker") is None:
        return {"status": "absent", "reason": "docker_cli_unavailable", "exports": []}
    env = _environment(root)
    projects = set()
    for compose in compose_files:
        config = _json([str(root / ".harness/bin/awoki-compose"), "-f", str(compose),
                        "config", "--format", "json"], root=root, env=env)
        name = config.get("name") if isinstance(config, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", name):
            raise NetworkArchiveError("could not resolve the exact monitor Compose project")
        projects.add(name)
    volumes = []
    for project in sorted(projects):
        names = _run(["docker", "volume", "ls", "-q", "--filter", "label=com.docker.compose.project=" + project,
                      "--filter", "label=com.docker.compose.volume=" + VOLUME_ROLE], root=root, env=env).split()
        if len(names) > 1 or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,255}", name) for name in names):
            raise NetworkArchiveError("ambiguous monitor log volume selection")
        volumes.extend((name, project) for name in names)
    if not volumes:
        return {"status": "absent", "reason": "no_retained_volume", "exports": []}
    image = _one_inspection(["docker", "image", "inspect", IMAGE], root=root, env=env)
    image_id = image.get("Id", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise NetworkArchiveError("cached monitor export image could not be verified; no image was pulled")
    _private_directory(root / ".network-monitor")
    histories = root / ".network-monitor/archives"
    _private_directory(histories)
    exports = []
    try:
        for name, project in volumes:
            exports.append(_export_volume(name, project, image_id, histories, root=root, env=env))
    except BaseException:
        for item in exports:
            shutil.rmtree(item["directory"])
        raise
    return {"status": "exported", "exports": exports}
