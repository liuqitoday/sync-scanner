"""Deletion policy tests: mirroring destinations delete, archive destinations keep."""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_scanner import scanner
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.errors import ScannerError
from sync_scanner.identity import fingerprint
from sync_scanner.rclone import DeleteResult, TransferResult
from sync_scanner.scanner import FileInfo
from sync_scanner.runtime import RunArtifacts
from sync_scanner.service import Service


class FakeTransport:
    def __init__(self, roots):
        self.roots = roots
        self.calls = []
        self.fail_delete_paths = set()
        self.fail_delete_all = False
        self.delete_code = None
        self.budget_delete = False
        self.failure_scope = "file"

    def path(self, dest, mapping, rel=""):
        return self.roots[dest["name"]] / mapping["source"] / rel

    def stat(self, dest, mapping, rel):
        path = self.path(dest, mapping, rel)
        self.calls.append(("stat", dest["name"], rel))
        return {"Size": path.stat().st_size, "IsDir": False} if path.is_file() else None

    def list_files(self, dest, mapping):
        self.calls.append(("list", dest["name"]))
        root = self.path(dest, mapping)
        for path in sorted(root.rglob("*")):
            if path.is_file():
                yield {"Path": path.relative_to(root).as_posix(), "Size": path.stat().st_size, "IsDir": False}

    def copy(self, source, dest, mapping, files_path, log_path, max_bytes, max_seconds):
        names = Path(files_path).read_text().splitlines()
        self.calls.append(("copy", dest["name"], names, max_bytes, max_seconds))
        copied = set()
        with open(log_path, "w") as log:
            for name in names:
                local = Path(source["root"]) / name
                target = self.path(dest, mapping, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(local, target)
                copied.add(name)
                log.write(json.dumps({"level": "info", "msg": "Copied (replaced existing)", "object": name}) + "\n")
        return TransferResult(0, sum(Path(source["root"], name).stat().st_size for name in names), copied)

    def delete(self, dest, mapping, files_path, log_path, max_seconds):
        names = Path(files_path).read_text().splitlines()
        self.calls.append(("delete", dest["name"], names, max_seconds))
        if self.budget_delete:
            open(log_path, "w").close()
            return DeleteResult(10, set(), True, "injected delete budget")
        deleted = set()
        failures = {}
        failed = False
        with open(log_path, "w") as log:
            for name in names:
                if self.fail_delete_all or name in self.fail_delete_paths:
                    failed = True
                    failures[name] = {"kind": "transient", "scope": self.failure_scope,
                                      "reason": "HTTP 500", "retry_after": 0}
                    log.write(json.dumps({"level": "error", "msg": "Couldn't delete: 500 Internal Server Error",
                                          "object": name}) + "\n")
                    continue
                target = self.path(dest, mapping, name)
                if target.exists():
                    target.unlink()
                    deleted.add(name)
                    log.write(json.dumps({"level": "info", "msg": "Deleted", "object": name}) + "\n")
        code = self.delete_code if self.delete_code is not None else (1 if failed else 0)
        return DeleteResult(code, deleted, code in (8, 10),
                            "injected delete failure" if code else None, failures, None)

    def download(self, dest, mapping, rel, target):
        shutil.copyfile(self.path(dest, mapping, rel), target)


class DeletionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.local = self.base / "local"
        self.local.mkdir()
        (self.local / "existing.txt").write_bytes(b"original")
        roots = {name: self.base / name for name in ("mirror", "archive")}
        for root in roots.values():
            shutil.copytree(self.local, root / "photos")
        conf = self.base / "rclone.conf"
        conf.write_text("[mirror]\ntype = webdav\nurl = http://localhost:8080\n"
                        "[archive]\ntype = webdav\nurl = http://localhost:8081\n")
        conf.chmod(0o600)
        raw = {"general": {"db": str(self.base / "state.db"), "log_dir": str(self.base / "logs"),
                           "lock": str(self.base / "lock"), "rclone": "rclone",
                           "rclone_config": str(conf), "batch_size": 2},
               "sources": [{"name": "photos", "root": str(self.local)}],
               "destinations": [
                   {"name": "mirror", "remote": "mirror", "missing_policy": "delete",
                    "confirm_delete": True, "maps": [{"source": "photos", "remote_base": "/photos"}]},
                   {"name": "archive", "remote": "archive",
                    "maps": [{"source": "photos", "remote_base": "/photos"}]}],
               "change_guard": {"enabled": True}}
        config_file = self.base / "config.json"
        config_file.write_text(json.dumps(raw))
        self.config = load_config(config_file)
        self.destinations = self.config["destinations"]
        self.db = Manifest(self.config["general"]["db"], create=True)
        self.db.sync_config(self.config)
        self.transport = FakeTransport(roots)
        self.service = Service(self.config, self.db, self.transport, self.artifacts())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def artifacts(self):
        return RunArtifacts(self.base / "logs", 30)

    def adopt(self):
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        self.transport.calls.clear()

    def run_upload(self, **overrides):
        self.service.artifacts = self.artifacts()
        run_id = self.db.start_run("run")
        return self.service.run(self.destinations, run_id, time.monotonic(), **overrides)

    def status(self):
        return self.service.status(self.destinations)["destinations"]

    def deletes(self):
        return [call for call in self.transport.calls if call[0] == "delete"]

    def test_plan_previews_and_mirror_deletes_while_archive_keeps(self):
        self.adopt()
        path = self.local / "existing.txt"
        metadata = path.stat()
        path.unlink()
        plan = self.service.plan(self.destinations, limit=20)
        mirror = plan["destinations"]["mirror"]
        self.assertEqual(mirror["deletable"], 1)
        self.assertEqual([item["path"] for item in mirror["delete_files"]], ["existing.txt"])
        self.assertTrue(any("missing_policy=delete" in warning for warning in plan["warnings"]))
        self.assertEqual(plan["destinations"]["archive"]["deletable"], 0)

        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["mirror"]["deleted"], 1)
        self.assertEqual(result["destinations"]["archive"]["deleted"], 0)
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertTrue((self.transport.roots["archive"] / "photos/existing.txt").exists())
        status = self.status()
        self.assertEqual((status["mirror"]["deleted"], status["mirror"]["missing"]), (1, 0))
        self.assertEqual((status["archive"]["deleted"], status["archive"]["missing"]), (0, 1))

        self.transport.calls.clear()
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertEqual(self.deletes(), [])

        path.write_bytes(b"original")
        os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual(repaired["destinations"]["mirror"]["uploaded"], 1)
        self.assertEqual((self.transport.roots["mirror"] / "photos/existing.txt").read_bytes(), b"original")

    def test_status_shows_pending_deletion_before_run(self):
        self.adopt()
        (self.local / "existing.txt").unlink()
        source = self.config["sources"][0]
        self.service.observe(self.destinations)
        self.db.persist_observation([source])
        status = self.status()
        self.assertEqual((status["mirror"]["deletable"], status["mirror"]["deleted"], status["mirror"]["missing"]), (1, 0, 1))
        self.assertEqual(status["archive"]["deletable"], 0)
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        status = self.status()
        self.assertEqual((status["mirror"]["deletable"], status["mirror"]["deleted"], status["mirror"]["missing"]), (0, 1, 0))

    def test_rename_keeps_old_remote_until_upload_fits_the_budget(self):
        self.adopt()
        (self.local / "existing.txt").rename(self.local / "renamed.txt")
        limited = self.run_upload(max_transfer="1B")
        self.assertEqual(limited["exit_code"], 8, limited)
        mirror = limited["destinations"]["mirror"]
        self.assertEqual((mirror["uploaded"], mirror["deleted"], mirror["delete_deferred"]), (0, 0, 1))
        self.assertFalse(self.deletes())
        self.assertEqual((self.transport.roots["mirror"] / "photos/existing.txt").read_bytes(), b"original")
        self.assertFalse((self.transport.roots["mirror"] / "photos/renamed.txt").exists())

        self.transport.calls.clear()
        completed = self.run_upload()
        self.assertEqual(completed["exit_code"], 0, completed)
        self.assertEqual((self.transport.roots["mirror"] / "photos/renamed.txt").read_bytes(), b"original")
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        operations = [call[0] for call in self.transport.calls if call[1] == "mirror"]
        self.assertLess(operations.index("copy"), operations.index("delete"))

    def test_rename_upload_failure_defers_only_the_affected_destination(self):
        self.destinations[1].update(missing_policy="delete", confirm_delete=True)
        self.adopt()
        (self.local / "existing.txt").rename(self.local / "renamed.txt")
        copy = self.transport.copy

        def fail_mirror(source, dest, mapping, files_path, log_path, max_bytes, max_seconds):
            if dest["name"] == "mirror":
                Path(log_path).touch()
                return TransferResult(1, 0, set(), error="HTTP 413")
            return copy(source, dest, mapping, files_path, log_path, max_bytes, max_seconds)

        with mock.patch.object(self.transport, "copy", side_effect=fail_mirror):
            failed = self.run_upload()
        self.assertEqual(failed["exit_code"], 1, failed)
        mirror = failed["destinations"]["mirror"]
        self.assertEqual((mirror["failed"], mirror["deleted"], mirror["delete_deferred"]), (1, 0, 1))
        self.assertEqual(failed["destinations"]["archive"]["uploaded"], 1)
        self.assertEqual(failed["destinations"]["archive"]["deleted"], 1)
        self.assertEqual([call[1] for call in self.deletes()], ["archive"])
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertEqual((self.transport.roots["mirror"] / "photos/renamed.txt").read_bytes(), b"original")
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())

    def test_max_file_size_does_not_allow_deleting_an_unuploaded_rename(self):
        self.adopt()
        (self.local / "existing.txt").rename(self.local / "renamed.txt")
        self.config["general"]["max_file_size"] = "1B"
        limited = self.run_upload()
        self.assertEqual(limited["exit_code"], 1, limited)
        self.assertEqual(limited["destinations"]["mirror"]["delete_deferred"], 1)
        self.assertFalse(self.deletes())
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())

    def test_retry_waiting_rename_keeps_the_previous_remote_copy(self):
        self.config["retry"].update(enabled=True, wait_in_run=False)
        self.service.retry.policy.update(self.config["retry"])
        self.adopt()
        (self.local / "existing.txt").rename(self.local / "renamed.txt")
        diagnostic = {"kind": "transient", "scope": "file", "reason": "HTTP 503", "retry_after": 60}
        with mock.patch.object(self.transport, "copy", return_value=TransferResult(
                1, 0, set(), error="HTTP 503", failures={"renamed.txt": diagnostic})):
            failed = self.run_upload()
        self.assertEqual(failed["exit_code"], 1, failed)
        waiting = self.run_upload()
        self.assertEqual(waiting["exit_code"], 1, waiting)
        self.assertGreater(waiting["destinations"]["mirror"]["retry_waiting"], 0)
        self.assertEqual(waiting["destinations"]["mirror"]["delete_deferred"], 1)
        self.assertFalse(self.deletes())
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())

    def test_blacklisted_path_is_not_deleted(self):
        self.adopt()
        (self.local / "existing.txt").unlink()
        self.config["general"]["blacklist"] = ["existing.txt"]
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["mirror"]["deleted"], 0)
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())

    def test_unreadable_subtree_never_deletes(self):
        (self.local / "blocked").mkdir()
        (self.local / "blocked/keep.txt").write_bytes(b"keep")
        for name in ("mirror", "archive"):
            (self.transport.roots[name] / "photos/blocked").mkdir()
            (self.transport.roots[name] / "photos/blocked/keep.txt").write_bytes(b"keep")
        self.adopt()
        (self.local / "blocked/keep.txt").unlink()
        original = scanner._open_relative_directory

        def deny(root_fd, relative):
            if relative == "blocked":
                raise PermissionError("test failure")
            return original(root_fd, relative)

        with mock.patch.object(scanner, "_open_relative_directory", side_effect=deny):
            result = self.run_upload()
        self.assertEqual(result["exit_code"], 5, result)
        self.assertTrue(result["change_guard"]["blocked"])
        self.assertTrue((self.transport.roots["mirror"] / "photos/blocked/keep.txt").exists())
        self.assertFalse(self.deletes())

    def test_change_guard_blocks_a_mass_deletion_before_any_remote_delete(self):
        for index in range(24):
            (self.local / ("file-%02d.txt" % index)).write_bytes(b"x")
            for name in ("mirror", "archive"):
                (self.transport.roots[name] / "photos" / ("file-%02d.txt" % index)).write_bytes(b"x")
        self.adopt()
        for index in range(21):
            (self.local / ("file-%02d.txt" % index)).unlink()
        self.transport.calls.clear()
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 5, result)
        self.assertTrue(result["change_guard"]["blocked"])
        self.assertFalse(self.deletes())
        self.assertTrue((self.transport.roots["mirror"] / "photos/file-00.txt").exists())

    def test_failed_delete_keeps_state_missing_and_retries_next_run(self):
        self.adopt()
        (self.local / "existing.txt").unlink()
        self.transport.fail_delete_all = True
        failed = self.run_upload()
        self.assertEqual(failed["exit_code"], 1, failed)
        self.assertEqual(failed["destinations"]["mirror"]["delete_failed"], 1)
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        status = self.status()["mirror"]
        self.assertEqual((status["deleted"], status["missing"]), (0, 1))

        self.transport.calls.clear()
        self.transport.fail_delete_all = False
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual(repaired["destinations"]["mirror"]["deleted"], 1)
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertEqual(self.status()["mirror"]["deleted"], 1)

    def test_delete_duration_budget_defers_and_retries(self):
        self.adopt()
        (self.local / "existing.txt").unlink()
        self.transport.budget_delete = True
        deferred = self.run_upload()
        self.assertEqual(deferred["exit_code"], 8, deferred)
        self.assertEqual(deferred["destinations"]["mirror"]["delete_deferred"], 1)
        self.assertTrue(deferred["destinations"]["mirror"]["budget_exhausted"])
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertEqual(self.status()["mirror"]["missing"], 1)

        self.transport.calls.clear()
        self.transport.budget_delete = False
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual(repaired["destinations"]["mirror"]["deleted"], 1)
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())

    def test_one_failing_path_does_not_block_later_delete_batches(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.local / name).write_bytes(name.encode())
            for destination in ("mirror", "archive"):
                (self.transport.roots[destination] / "photos" / name).write_bytes(name.encode())
        self.config["general"]["batch_size"] = 1
        self.adopt()
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.local / name).unlink()
        self.transport.fail_delete_paths.add("a.txt")
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1, result)
        mirror = result["destinations"]["mirror"]
        self.assertEqual((mirror["deleted"], mirror["delete_failed"]), (2, 1))
        self.assertTrue((self.transport.roots["mirror"] / "photos/a.txt").exists())
        self.assertFalse((self.transport.roots["mirror"] / "photos/b.txt").exists())
        self.assertFalse((self.transport.roots["mirror"] / "photos/c.txt").exists())

        self.transport.calls.clear()
        self.transport.fail_delete_paths.clear()
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertFalse((self.transport.roots["mirror"] / "photos/a.txt").exists())

    def test_partial_delete_only_commits_confirmed_paths(self):
        (self.local / "second.txt").write_bytes(b"second")
        for name in ("mirror", "archive"):
            (self.transport.roots[name] / "photos/second.txt").write_bytes(b"second")
        self.adopt()
        (self.local / "existing.txt").unlink()
        (self.local / "second.txt").unlink()
        self.transport.fail_delete_paths.add("second.txt")
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1, result)
        mirror = result["destinations"]["mirror"]
        self.assertEqual((mirror["deleted"], mirror["delete_failed"]), (1, 1))
        self.assertFalse((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertTrue((self.transport.roots["mirror"] / "photos/second.txt").exists())
        status = self.status()["mirror"]
        self.assertEqual((status["deleted"], status["missing"]), (1, 1))

        self.transport.calls.clear()
        self.transport.fail_delete_paths.clear()
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual(repaired["destinations"]["mirror"]["deleted"], 1)
        self.assertFalse((self.transport.roots["mirror"] / "photos/second.txt").exists())

    def test_deletion_skips_a_file_that_reappears_after_the_scan(self):
        self.adopt()
        path = self.local / "existing.txt"
        metadata = path.stat()
        path.unlink()

        reappeared = FileInfo("existing.txt", metadata.st_size, metadata.st_mtime_ns, metadata.st_ino)
        with mock.patch("sync_scanner.deletion.stat_if_exists", return_value=reappeared):
            result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(self.deletes())
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())
        self.assertEqual(result["destinations"]["mirror"]["delete_skipped"], 1)

    def test_candidates_require_evidence_absence_and_a_readable_path(self):
        self.adopt()
        source = self.config["sources"][0]
        destination = self.destinations[0]
        signature = fingerprint(self.config, source, destination, destination["maps"][0])
        (self.local / "existing.txt").unlink()
        self.db.observe([source])
        self.db.persist_observation([source])
        self.assertEqual(self.db.deletable_count(source, destination, signature), 1)
        self.assertEqual(len(list(self.db.deletion_candidates(source, destination, signature))), 1)
        self.assertEqual(len(list(self.db.deletion_candidates(
            source, destination, signature, blacklist=["existing.txt"]))), 0)

        # A pending upload has no successful-copy evidence to delete.
        with self.db.conn:
            self.db.conn.execute("UPDATE upload SET status='pending'")
        self.assertEqual(self.db.deletable_count(source, destination, signature), 0)
        with self.db.conn:
            self.db.conn.execute("UPDATE upload SET status='missing'")
            self.db.conn.execute("INSERT INTO scan_error VALUES('photos','')")
        self.assertEqual(self.db.deletable_count(source, destination, signature), 0)
        self.assertEqual(list(self.db.deletion_candidates(source, destination, signature)), [])

    def test_keep_only_configuration_never_deletes(self):
        raw = json.loads((self.base / "config.json").read_text())
        raw["destinations"][0].pop("missing_policy")
        raw["destinations"][0].pop("confirm_delete")
        (self.base / "config.json").write_text(json.dumps(raw))
        self.config = load_config(self.base / "config.json")
        self.destinations = self.config["destinations"]
        self.service = Service(self.config, self.db, self.transport, self.artifacts())
        self.adopt()
        (self.local / "existing.txt").unlink()
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(self.deletes())
        self.assertTrue((self.transport.roots["mirror"] / "photos/existing.txt").exists())


if __name__ == "__main__":
    unittest.main()
