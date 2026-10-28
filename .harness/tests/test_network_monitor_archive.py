from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import network_monitor_archive as archive


def tar_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            if kind == tarfile.SYMTYPE:
                info.linkname = "/outside"
            tar.addfile(info, io.BytesIO(data) if info.size else None)
    return output.getvalue()


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / ".harness/bin").mkdir(parents=True)
        (self.root / ".harness/bin/awoki-compose").touch()
        for name in archive.COMPOSE_FILES.values():
            (self.root / name).write_text("services: {}\n")
        self.calls = []
        self.project_by_file = {name: "fixture-project" for name in archive.COMPOSE_FILES.values()}
        self.volume_names = {"fixture-project": ["fixture-project_awoki_network_monitor_logs"]}
        self.consumer_state = None
        self.wrong_volume_label = False
        self.helper_id = "a" * 64
        self.image_id = "sha256:" + "b" * 64
        self.helper_labels = {}
        self.helper_name = ""
        self.helper_exists = False
        self.fail_create = False
        self.fail_capture = False
        self.query_error = False
        self.content = {"activity.jsonl": b'{"event":"synthetic"}\n',
                        "activity.log.1": "Zażółć 🧪\n".encode()}
        self.patches = [mock.patch.object(archive.shutil, "which", return_value="/fixture/docker"),
                        mock.patch.object(archive, "_run", side_effect=self.run_docker),
                        mock.patch.object(archive, "_stream_capture", side_effect=self.capture)]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_docker(self, command, **kwargs):
        self.calls.append((list(command), kwargs))
        if command[0].endswith("awoki-compose"):
            if self.query_error:
                raise archive.NetworkArchiveError("synthetic query failure")
            return json.dumps({"name": self.project_by_file[Path(command[2]).name],
                               "services": {"hidden": {"environment": {"DUMMY_SECRET": "never-output"}}}})
        if command[:3] == ["docker", "volume", "ls"]:
            project = next(arg.split("=", 2)[2] for arg in command if arg.startswith("label=com.docker.compose.project="))
            self.assertIn("label=com.docker.compose.volume=" + archive.VOLUME_ROLE, command)
            return "\n".join(self.volume_names.get(project, []))
        if command[:3] == ["docker", "volume", "inspect"]:
            name = command[-1]
            project = next(project for project, names in self.volume_names.items() if name in names)
            return json.dumps([{"Name": name, "Labels": {
                "com.docker.compose.project": "wrong-project" if self.wrong_volume_label else project,
                "com.docker.compose.volume": archive.VOLUME_ROLE}}])
        if command[:3] == ["docker", "image", "inspect"]:
            self.assertEqual(command[-1], archive.IMAGE)
            return json.dumps([{"Id": self.image_id}])
        if command[:3] == ["docker", "ps", "-aq"]:
            if any(arg.startswith("name=") for arg in command):
                return self.helper_id if self.helper_exists else ""
            return "writer-id" if self.consumer_state else ""
        if command[:2] == ["docker", "inspect"]:
            if command[-1] == "writer-id":
                volume = next(iter(next(iter(self.volume_names.values()))))
                return json.dumps([{"Id": "writer-id", "State": {"Status": self.consumer_state},
                                    "Mounts": [{"Type": "volume", "Name": volume}]}])
            self.assertEqual(command[-1], self.helper_id)
            return json.dumps([{"Id": self.helper_id, "Name": "/" + self.helper_name,
                                "Config": {"Labels": self.helper_labels}}])
        if command[:2] == ["docker", "create"]:
            self.helper_name = command[command.index("--name") + 1]
            label = command[command.index("--label") + 1]
            key, value = label.split("=", 1)
            self.helper_labels = {key: value}
            self.helper_exists = True
            if self.fail_create:
                raise archive.NetworkArchiveError("synthetic interrupted create")
            return self.helper_id + "\n"
        if command[:3] == ["docker", "rm", "-f"]:
            self.assertEqual(command[-1], self.helper_id)
            self.helper_exists = False
            return self.helper_id + "\n"
        self.fail("unexpected Docker command " + repr(command[:3]))

    def capture(self, identity, destination, **kwargs):
        self.assertEqual(identity, self.helper_id)
        if self.fail_capture:
            destination.write_bytes(b"partial")
            raise archive.NetworkArchiveError("synthetic capture failure")
        destination.write_bytes(tar_bytes([(name, data, tarfile.REGTYPE) for name, data in self.content.items()]))

    def snapshots(self):
        path = self.root / ".network-monitor/archives"
        return list(path.iterdir()) if path.exists() else []

    def test_absent_docker_does_not_query_or_create_history(self):
        with mock.patch.object(archive.shutil, "which", return_value=None):
            self.assertEqual(archive.export_logs(self.root),
                             {"status": "absent", "reason": "docker_cli_unavailable", "exports": []})
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_absent_compose_files_does_not_query_docker(self):
        for name in archive.COMPOSE_FILES.values():
            (self.root / name).unlink()
        self.assertEqual(archive.export_logs(self.root),
                         {"status": "absent", "reason": "no_compose_files", "exports": []})
        self.assertEqual(self.calls, [])

    def test_absent_volumes_does_not_launch_or_create_history(self):
        self.volume_names = {}
        self.assertEqual(archive.export_logs(self.root),
                         {"status": "absent", "reason": "no_retained_volume", "exports": []})
        self.assertFalse(any(command[:2] == ["docker", "create"] for command, _ in self.calls))
        self.assertFalse((self.root / ".network-monitor").exists())

    def test_failed_query_is_error_not_absence(self):
        self.query_error = True
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root)
        self.assertEqual(self.snapshots(), [])

    def test_shared_projects_are_deduplicated_and_logs_preserved(self):
        result = archive.export_logs(self.root)
        self.assertEqual(result["status"], "exported")
        self.assertEqual(len(result["exports"]), 1)
        history = Path(result["exports"][0]["directory"])
        self.assertEqual(result["exports"][0]["file_count"], 2)
        self.assertEqual(history.parent, self.root / ".network-monitor/archives")
        manifest = json.loads((history / "manifest.json").read_text())
        self.assertEqual(manifest["compose_project"], "fixture-project")
        self.assertEqual(manifest["file_count"], len(self.content))
        for row in manifest["files"]:
            self.assertEqual((history / row["name"]).read_bytes(), self.content[row["name"]])
            self.assertEqual(row["sha256"], hashlib.sha256(self.content[row["name"]]).hexdigest())
        self.assertFalse(self.helper_exists)
        self.assertEqual(len([command for command, _ in self.calls if command[:3] == ["docker", "volume", "ls"]]), 1)
        self.assertNotIn("never-output", json.dumps(result) + (history / "manifest.json").read_text())
        for directory in (history, history.parent, history.parent.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in history.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_runtime_selects_only_its_compose_file(self):
        archive.export_logs(self.root, runtime="mcp")
        configs = [command for command, _ in self.calls if command[0].endswith("awoki-compose")]
        self.assertEqual(len(configs), 1)
        self.assertEqual(Path(configs[0][2]).name, "docker-compose.yml")
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root, runtime="unrecognized")

    def test_different_projects_export_separately(self):
        self.project_by_file["docker-compose.opencode.yml"] = "second-project"
        self.volume_names["second-project"] = ["second-project_awoki_network_monitor_logs"]
        result = archive.export_logs(self.root)
        self.assertEqual({row["compose_project"] for row in result["exports"]}, {"fixture-project", "second-project"})

    def test_uncertain_or_active_volume_users_refuse_capture(self):
        for state in ("running", "paused", "restarting", "created", "removing", "unknown"):
            with self.subTest(state=state):
                self.consumer_state = state
                self.calls.clear()
                with self.assertRaisesRegex(archive.NetworkArchiveError, "stop every container"):
                    archive.export_logs(self.root)
                self.assertEqual(self.snapshots(), [])
                self.assertFalse(any(command[:2] == ["docker", "create"] for command, _ in self.calls))

    def test_stopped_container_or_retained_volume_after_down_can_export(self):
        for state in ("exited", "dead", None):
            with self.subTest(state=state):
                self.consumer_state = state
                self.assertEqual(archive.export_logs(self.root)["status"], "exported")
        self.assertEqual(len(self.snapshots()), 3)

    def test_wrong_volume_labels_or_multiple_candidates_are_rejected(self):
        self.wrong_volume_label = True
        with self.assertRaisesRegex(archive.NetworkArchiveError, "ownership"):
            archive.export_logs(self.root)
        self.wrong_volume_label = False
        self.volume_names["fixture-project"].append("another_volume")
        with self.assertRaisesRegex(archive.NetworkArchiveError, "ambiguous"):
            archive.export_logs(self.root)
        self.assertEqual(self.snapshots(), [])

    def test_helper_has_no_network_credentials_caps_or_host_mounts(self):
        with mock.patch.dict(os.environ, {"AWOKI_EMBEDDING_API_KEY": "dummy-private-key", "HTTP_PROXY": "dummy-proxy"}):
            archive.export_logs(self.root)
        command, kwargs = next(row for row in self.calls if row[0][:2] == ["docker", "create"])
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertEqual(command[command.index("--pull") + 1], "never")
        self.assertEqual(command[command.index("--cap-drop") + 1], "ALL")
        self.assertIn("--read-only", command)
        self.assertIn(self.image_id, command)
        self.assertNotIn(archive.IMAGE, command)
        self.assertEqual(command[command.index("--mount") + 1],
                         "type=volume,src=fixture-project_awoki_network_monitor_logs,dst=/logs,readonly")
        self.assertEqual(command[command.index(self.image_id) + 1:][:3],
                         ["-i", "PATH=/usr/local/bin:/usr/bin:/bin", "python3"])
        self.assertNotIn("AWOKI_EMBEDDING_API_KEY", kwargs["env"])
        self.assertNotIn("HTTP_PROXY", kwargs["env"])

    def test_capture_failure_cleans_exact_helper_and_leaves_no_partial_history(self):
        self.fail_capture = True
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root)
        self.assertFalse(self.helper_exists)
        self.assertEqual(self.snapshots(), [])
        removals = [command for command, _ in self.calls if command[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", "-f", self.helper_id]])

    def test_interrupted_create_recovers_only_exact_owned_helper(self):
        self.fail_create = True
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root)
        self.assertFalse(self.helper_exists)
        self.assertEqual(self.snapshots(), [])
        recovery = [command for command, _ in self.calls if any(arg.startswith("name=^/") for arg in command)]
        self.assertEqual(len(recovery), 1)
        self.assertIn("name=^/" + self.helper_name + "$", recovery[0])

    def test_destination_symlinks_are_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / ".network-monitor").symlink_to(outside)
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root)
        self.assertEqual(list(outside.iterdir()), [])
        (self.root / ".network-monitor").unlink()
        (self.root / ".network-monitor").mkdir()
        (self.root / ".network-monitor/archives").symlink_to(outside)
        with self.assertRaises(archive.NetworkArchiveError):
            archive.export_logs(self.root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_later_volume_failure_rolls_back_only_this_invocation(self):
        previous = archive.export_logs(self.root)["exports"][0]["directory"]
        self.project_by_file["docker-compose.opencode.yml"] = "second-project"
        self.volume_names["second-project"] = ["second-project_awoki_network_monitor_logs"]
        original = self.capture
        count = 0
        def second_fails(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise archive.NetworkArchiveError("synthetic second-volume failure")
            return original(*args, **kwargs)
        with mock.patch.object(archive, "_stream_capture", side_effect=second_fails):
            with self.assertRaises(archive.NetworkArchiveError):
                archive.export_logs(self.root)
        self.assertEqual(self.snapshots(), [Path(previous)])
        self.assertFalse(self.helper_exists)

    def test_second_export_preserves_first_snapshot(self):
        first = archive.export_logs(self.root)["exports"][0]
        first_bytes = {path.name: path.read_bytes() for path in Path(first["directory"]).iterdir()}
        self.content["activity.jsonl"] = b'{"event":"later"}\n'
        second = archive.export_logs(self.root)["exports"][0]
        self.assertNotEqual(first["directory"], second["directory"])
        self.assertEqual({path.name: path.read_bytes() for path in Path(first["directory"]).iterdir()}, first_bytes)

    def test_failed_publication_removes_new_history_and_keeps_previous(self):
        previous = archive.export_logs(self.root)["exports"][0]["directory"]
        with mock.patch.object(archive.os, "rename", side_effect=OSError("synthetic publication failure")):
            with self.assertRaises(archive.NetworkArchiveError) as caught:
                archive.export_logs(self.root)
        self.assertEqual(str(caught.exception), "filesystem operation failed during monitor log export")
        self.assertEqual(self.snapshots(), [Path(previous)])
        self.assertFalse(self.helper_exists)

    def test_staging_filesystem_failure_uses_public_error_contract(self):
        with mock.patch.object(archive.tempfile, "TemporaryDirectory", side_effect=OSError("private-path")):
            with self.assertRaises(archive.NetworkArchiveError) as caught:
                archive.export_logs(self.root)
        self.assertEqual(str(caught.exception), "filesystem operation failed during monitor log export")
        self.assertEqual(self.snapshots(), [])
        self.assertFalse(self.helper_exists)

    def test_interruption_rolls_back_completed_exports_and_is_not_normalized(self):
        self.project_by_file["docker-compose.opencode.yml"] = "second-project"
        self.volume_names["second-project"] = ["second-project_awoki_network_monitor_logs"]
        original = self.capture
        count = 0
        def interrupt_second(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise KeyboardInterrupt()
            return original(*args, **kwargs)
        with mock.patch.object(archive, "_stream_capture", side_effect=interrupt_second):
            with self.assertRaises(KeyboardInterrupt):
                archive.export_logs(self.root)
        self.assertEqual(self.snapshots(), [])
        self.assertFalse(self.helper_exists)

    def test_publication_is_one_complete_directory_rename(self):
        original = os.rename
        observed = []
        def verify_then_rename(source, target):
            self.assertEqual(Path(source).parent.parent, self.root / ".network-monitor")
            self.assertEqual(Path(target).parent, self.root / ".network-monitor/archives")
            self.assertEqual(self.snapshots(), [])
            self.assertEqual({p.name for p in Path(source).iterdir()}, {*self.content, "manifest.json"})
            observed.append((source, target))
            return original(source, target)
        with mock.patch.object(archive.os, "rename", side_effect=verify_then_rename):
            archive.export_logs(self.root)
        self.assertEqual(len(observed), 1)

    def test_collision_refuses_to_overwrite_an_existing_snapshot(self):
        moment = archive.dt.datetime(2026, 10, 19, tzinfo=archive.dt.timezone.utc)
        with mock.patch.object(archive.uuid, "uuid4", return_value=SimpleNamespace(hex="c" * 32)), \
                mock.patch.object(archive.dt, "datetime") as clock:
            clock.now.return_value = moment
            previous = archive.export_logs(self.root)["exports"][0]["directory"]
            before = {path.name: path.read_bytes() for path in Path(previous).iterdir()}
            self.content["activity.log"] = b"later"
            with self.assertRaisesRegex(archive.NetworkArchiveError, "already exists"):
                archive.export_logs(self.root)
        self.assertEqual(self.snapshots(), [Path(previous)])
        self.assertEqual({path.name: path.read_bytes() for path in Path(previous).iterdir()}, before)

    def test_unverified_helper_is_never_removed(self):
        original = self.capture
        def lose_label(*args, **kwargs):
            original(*args, **kwargs)
            self.helper_labels = {archive.EXPORT_LABEL: "another-invocation"}
        with mock.patch.object(archive, "_stream_capture", side_effect=lose_label):
            with self.assertRaisesRegex(archive.NetworkArchiveError, "unverified"):
                archive.export_logs(self.root)
        self.assertFalse(any(command[:2] == ["docker", "rm"] for command, _ in self.calls))
        self.assertEqual(self.snapshots(), [])


class CaptureValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / "history"
        self.destination.mkdir()

    def extract(self, entries):
        path = self.root / "capture.tar"
        path.write_bytes(tar_bytes(entries))
        return archive._extract_capture(path, self.destination)

    def test_unsafe_names_types_duplicates_and_unknown_state_are_rejected(self):
        cases = [
            [("../activity.log", b"x", tarfile.REGTYPE)],
            [("/activity.log", b"x", tarfile.REGTYPE)],
            [("status.json", b"{}", tarfile.REGTYPE)],
            [("activity.log.4", b"x", tarfile.REGTYPE)],
            [("activity.log", b"", tarfile.SYMTYPE)],
            [("activity.log", b"", tarfile.FIFOTYPE)],
            [("activity.log", b"a", tarfile.REGTYPE), ("activity.log", b"b", tarfile.REGTYPE)],
        ]
        for case in cases:
            with self.subTest(case=case):
                for path in self.destination.iterdir():
                    path.unlink()
                with self.assertRaises(archive.NetworkArchiveError):
                    self.extract(case)

    def test_per_file_and_total_size_are_bounded(self):
        with mock.patch.object(archive, "MAX_FILE_BYTES", 5):
            with self.assertRaises(archive.NetworkArchiveError):
                self.extract([("activity.log", b"123456", tarfile.REGTYPE)])
        with mock.patch.object(archive, "MAX_TOTAL_BYTES", 5):
            with self.assertRaises(archive.NetworkArchiveError):
                self.extract([("activity.log", b"123", tarfile.REGTYPE),
                              ("activity.jsonl", b"456", tarfile.REGTYPE)])

    def test_empty_retained_volume_is_explicit_empty_history(self):
        self.assertEqual(self.extract([]), [])

    def helper(self, source):
        return subprocess.run([sys.executable, "-c", archive.HELPER_SOURCE, str(source)],
                              capture_output=True, timeout=10, env={"PATH": os.environ["PATH"]})

    def test_actual_collector_preserves_all_eight_files_exactly(self):
        source = self.root / "source"
        source.mkdir()
        expected = {name: (name + " żółw\n").encode() for name in archive.ALLOWED_FILES}
        for name, data in expected.items():
            (source / name).write_bytes(data)
        result = self.helper(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        capture = self.root / "capture.tar"
        capture.write_bytes(result.stdout)
        files = archive._extract_capture(capture, self.destination)
        self.assertEqual(len(files), 8)
        self.assertEqual({path.name: path.read_bytes() for path in self.destination.iterdir()}, expected)

    def test_actual_collector_rejects_symlinks_special_unknown_and_large_files(self):
        for kind in ("symlink", "fifo", "directory", "unknown", "oversize"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.root) as temporary:
                source = Path(temporary)
                path = source / "activity.log"
                if kind == "symlink":
                    path.symlink_to(self.root / "outside")
                elif kind == "fifo":
                    os.mkfifo(path)
                elif kind == "directory":
                    path.mkdir()
                elif kind == "unknown":
                    (source / "status.json").write_text("{}")
                else:
                    with path.open("wb") as output:
                        output.truncate(archive.MAX_FILE_BYTES + 1)
                result = self.helper(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(str(source).encode(), result.stderr)

    def stream_process(self, source, *, limit=None):
        real_popen = subprocess.Popen
        processes = []
        def launch(_command, **kwargs):
            process = real_popen([sys.executable, "-u", "-c", source], **kwargs)
            processes.append(process)
            return process
        patches = [mock.patch.object(archive.subprocess, "Popen", side_effect=launch)]
        if limit is not None:
            patches.append(mock.patch.object(archive, "MAX_WIRE_BYTES", limit))
        for patch in patches:
            patch.start()
        try:
            archive._stream_capture("fixture-helper", self.root / "stream.tar", root=self.root,
                                    env={"PATH": os.environ["PATH"]})
        finally:
            for patch in reversed(patches):
                patch.stop()
            self.assertTrue(processes)
            self.assertTrue(all(process.poll() is not None for process in processes))

    def test_stream_is_exact_and_reaps_the_helper_client(self):
        self.stream_process("import sys; sys.stdout.buffer.write(b'synthetic-tar')")
        self.assertEqual((self.root / "stream.tar").read_bytes(), b"synthetic-tar")

    def test_oversized_stream_is_stopped_and_reaped(self):
        with self.assertRaisesRegex(archive.NetworkArchiveError, "transfer bound"):
            self.stream_process("import sys, time; sys.stdout.buffer.write(b'x'*256); time.sleep(30)", limit=128)

    def test_failed_helper_diagnostics_are_not_exposed(self):
        with self.assertRaises(archive.NetworkArchiveError) as error:
            self.stream_process("import sys; print('dummy-private-content', file=sys.stderr); sys.exit(2)")
        self.assertNotIn("dummy-private-content", str(error.exception))

    def test_process_termination_before_publication_cannot_pollute_saved_history(self):
        source = r'''
import io, os, pathlib, sys, tarfile, time
import network_monitor_archive as archive
root = pathlib.Path(sys.argv[1])
histories = root / '.network-monitor' / 'archives'
histories.mkdir(parents=True)
archive._volume = lambda *args, **kwargs: {}
archive._stopped = lambda *args, **kwargs: None
archive._run = lambda *args, **kwargs: 'a' * 64
archive._remove_helper = lambda *args, **kwargs: None
def capture(identity, destination, **kwargs):
    data = b'synthetic retained log\n'
    with tarfile.open(destination, mode='w', format=tarfile.USTAR_FORMAT) as output:
        member = tarfile.TarInfo('activity.log')
        member.size = len(data)
        output.addfile(member, io.BytesIO(data))
archive._stream_capture = capture
def before_publish(source, target):
    (root / 'ready').write_text(str(source))
    while True:
        time.sleep(60)
archive.os.rename = before_publish
archive._export_volume('fixture-volume', 'fixture-project', 'sha256:' + 'b' * 64,
                       histories, root=root, env={})
'''
        process = subprocess.Popen([sys.executable, "-c", source, str(self.root)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env={"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(archive.__file__).parent)})
        try:
            deadline = time.monotonic() + 5
            while not (self.root / "ready").exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue((self.root / "ready").exists(), "child did not reach pre-publication checkpoint")
            process.kill()
            process.wait(timeout=5)
            self.assertEqual(list((self.root / ".network-monitor/archives").iterdir()), [])
            pending = list((self.root / ".network-monitor").glob(".export-*"))
            self.assertEqual(len(pending), 1)
            self.assertTrue((pending[0] / "history/manifest.json").is_file())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()


if __name__ == "__main__":
    unittest.main()
