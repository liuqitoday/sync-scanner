"""State-machine tests with observable remote writes and injected failures."""

import json
import os
import shutil
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import ScannerError
from sync_scanner.rclone import TransferResult
from sync_scanner.runtime import RunArtifacts
from sync_scanner.service import Service
from sync_scanner.transfer import begin_batch


class FakeTransport:
    def __init__(self, roots):
        self.roots = roots
        self.calls = []
        self.fail_destinations = set()
        self.fail_paths = set()
        self.fail_list = False
        self.after_copy = None
        self.result_code = None
        self.bytes_override = None

    def path(self, dest, mapping, rel=""):
        return self.roots[dest["name"]] / mapping["source"] / rel

    def stat(self, dest, mapping, rel):
        path = self.path(dest, mapping, rel)
        self.calls.append(("stat", dest["name"], rel))
        return {"Size": path.stat().st_size, "IsDir": False} if path.is_file() else None

    def list_files(self, dest, mapping):
        self.calls.append(("list", dest["name"]))
        if self.fail_list:
            raise ScannerError("injected listing failure")
        root = self.path(dest, mapping)
        for path in sorted(root.rglob("*")):
            if path.is_file():
                yield {"Path": path.relative_to(root).as_posix(), "Size": path.stat().st_size, "IsDir": False}

    def copy(self, source, dest, mapping, files_path, log_path, max_bytes, max_seconds):
        names = Path(files_path).read_text().splitlines()
        self.calls.append(("copy", dest["name"], names, max_bytes, max_seconds))
        copied = set()
        used = 0
        failed = False
        with open(log_path, "w") as log:
            for name in names:
                if dest["name"] in self.fail_destinations or name in self.fail_paths:
                    failed = True
                    continue
                local = Path(source["root"]) / name
                if used + local.stat().st_size > max_bytes:
                    continue
                target = self.path(dest, mapping, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(local, target)
                used += local.stat().st_size
                copied.add(name)
                log.write(json.dumps({"level": "info", "msg": "Copied (replaced existing)", "object": name}) + "\n")
                if self.after_copy:
                    self.after_copy(local)
            log.write(json.dumps({"stats": {"bytes": used}}) + "\n")
        code = self.result_code if self.result_code is not None else (1 if failed else 0)
        count = self.bytes_override if self.bytes_override is not None else used
        return TransferResult(code, count, copied, code in (8, 10), "injected failure" if code else None)

    def download(self, dest, mapping, rel, target):
        shutil.copyfile(self.path(dest, mapping, rel), target)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.local = self.base / "local"
        self.local.mkdir()
        (self.local / "existing.txt").write_bytes(b"original")
        roots = {name: self.base / name for name in ("one", "two")}
        for root in roots.values():
            shutil.copytree(self.local, root / "photos")
        conf = self.base / "rclone.conf"
        conf.write_text("[one]\ntype = webdav\nurl = http://localhost:8080\n[two]\ntype = webdav\nurl = http://localhost:8081\n")
        conf.chmod(0o600)
        raw = {"general": {"db": str(self.base / "state.db"), "log_dir": str(self.base / "logs"),
                           "lock": str(self.base / "lock"), "rclone": "rclone", "rclone_config": str(conf),
                           "batch_size": 2},
               "sources": [{"name": "photos", "root": str(self.local)}],
               "destinations": [{"name": name, "remote": name, "maps": [{"source": "photos", "remote_base": "/photos"}]} for name in roots]}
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
        return result

    def run_upload(self, **overrides):
        self.service.artifacts = self.artifacts()
        run_id = self.db.start_run("run")
        return self.service.run(self.destinations, run_id, time.monotonic(), **overrides)

    def change(self, name="existing.txt", content=b"MODIFIED"):
        path = self.local / name
        old = path.stat()
        path.write_bytes(content)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 1000000000))

    def copies(self):
        return [c for c in self.transport.calls if c[0] == "copy"]

    def test_adopt_and_repeated_unchanged_runs_make_no_remote_calls(self):
        self.adopt()
        plan = self.service.plan(self.destinations)
        self.assertTrue(all(d["planned"] == 0 for d in plan["destinations"].values()))
        for _ in range(2):
            result = self.run_upload()
            self.assertEqual(result["exit_code"], 0, result)
            self.assertTrue(all(d["uploaded"] == 0 for d in result["destinations"].values()))
        self.assertEqual(self.transport.calls, [])

    def test_upload_order_size_desc_prefers_large_files(self):
        self.adopt()
        self.config["general"]["upload_order"] = "size_desc"
        (self.local / "small").write_bytes(b"x")
        (self.local / "large").write_bytes(b"x" * 300)
        (self.local / "medium").write_bytes(b"x" * 30)
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        first_batch = self.copies()[0]
        self.assertEqual(first_batch[1], "one")
        self.assertEqual(first_batch[2], ["large", "medium"])

    def test_blacklist_skips_exact_file_in_plan_run_and_status(self):
        self.adopt()
        (self.local / "keep").write_bytes(b"keep")
        (self.local / "skip").write_bytes(b"skip")
        self.config["general"]["blacklist"] = ["skip"]
        plan = self.service.plan(self.destinations)
        self.assertEqual(plan["destinations"]["one"]["planned"], 1)
        self.service.observe(self.destinations)
        self.db.persist_observation([self.config["sources"][0]])
        status = self.service.status(self.destinations)["destinations"]["one"]
        self.assertEqual((status["ok"], status["pending"]), (1, 1))
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 1)
        self.assertEqual(self.copies()[0][2], ["keep"])
        self.assertEqual(self.service.status(self.destinations)["destinations"]["one"]["pending"], 0)

    def test_same_size_change_new_old_mtime_and_unicode_zero_length(self):
        self.adopt()
        self.change()
        (self.local / "照片 空格'\"#.jpg").write_bytes(b"new")
        os.utime(self.local / "照片 空格'\"#.jpg", (1, 1))
        (self.local / "zero").touch()
        plan = self.service.plan(self.destinations)
        self.assertEqual(plan["destinations"]["one"]["planned"], 3)
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 3)
        self.assertEqual(len(self.copies()), 4)  # two batches per destination
        for root in self.transport.roots.values():
            self.assertEqual((root / "photos/existing.txt").read_bytes(), b"MODIFIED")
        self.transport.calls.clear()
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertFalse(self.copies())

    def test_delete_retains_remote_and_exact_reappearance_needs_no_copy(self):
        self.adopt()
        path = self.local / "existing.txt"
        old = path.stat()
        path.unlink()
        result = self.run_upload()
        self.assertEqual(result["missing_count"], 1)
        self.assertEqual(self.service.status(self.destinations)["destinations"]["one"]["missing"], 1)
        self.assertTrue((self.transport.roots["one"] / "photos/existing.txt").exists())
        path.write_bytes(b"original")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertFalse(self.copies())
        self.assertEqual(self.service.status(self.destinations)["destinations"]["one"]["ok"], 1)

    def test_failed_destination_does_not_prevent_second_success(self):
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["destinations"]["one"]["failed"], 1)
        self.assertEqual(result["destinations"]["two"]["uploaded"], 1)
        self.transport.calls.clear()
        self.transport.fail_destinations.clear()
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertEqual([c[1] for c in self.copies()], ["one"])

    def test_partial_copy_commits_only_explicit_success(self):
        self.adopt()
        (self.local / "a").write_bytes(b"one")
        (self.local / "b").write_bytes(b"two")
        self.transport.fail_paths.add("b")
        self.assertEqual(self.run_upload()["exit_code"], 1)
        status = self.service.status(self.destinations)["destinations"]["one"]
        self.assertEqual((status["ok"], status["failed"]), (2, 1))
        self.transport.calls.clear()
        self.transport.fail_paths.clear()
        self.run_upload()
        self.assertTrue(all(c[2] == ["b"] for c in self.copies()))

    def test_modification_during_copy_stays_pending(self):
        self.adopt()
        self.change()
        self.transport.after_copy = lambda local: local.write_bytes(b"another edit")
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 0)
        self.assertEqual(self.service.status(self.destinations)["destinations"]["one"]["pending"], 1)

    def test_global_bytes_are_shared_across_destinations(self):
        self.adopt()
        (self.local / "new").write_bytes(b"data")
        result = self.run_upload(max_transfer="5B")
        self.assertEqual(result["exit_code"], 8, result)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 1)
        self.assertEqual(result["destinations"]["two"]["uploaded"], 0)
        self.assertEqual(sum(d["bytes"] for d in result["destinations"].values()), 4)
        self.assertEqual(len(self.copies()), 1)

    def test_destination_budget_does_not_prevent_other_destination(self):
        self.adopt()
        self.destinations[0]["max_transfer"] = "2B"
        (self.local / "new").write_bytes(b"data")
        result = self.run_upload(max_transfer="8B")
        self.assertEqual(result["exit_code"], 8)
        self.assertEqual(result["destinations"]["two"]["uploaded"], 1)

    def test_expired_time_budget_starts_no_uploader(self):
        self.adopt()
        self.change()
        result = self.run_upload(max_duration="1ns")
        self.assertEqual(result["exit_code"], 8)
        self.assertFalse(self.copies())

    def test_rclone_time_and_byte_exit_codes_are_partial_budget(self):
        for code in (8, 10):
            self.adopt()
            self.change(content=("change%02d" % code).encode())
            self.transport.result_code = code
            result = self.run_upload()
            self.assertEqual(result["exit_code"], 8, result)

    def test_unadopted_mapping_cannot_upload_even_if_no_pending(self):
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(self.copies())

    def test_changed_endpoint_invalidates_adoption(self):
        self.adopt()
        conf = Path(self.config["general"]["rclone_config"])
        conf.write_text(conf.read_text().replace("localhost:8080", "localhost:9080"))
        self.db.sync_config(self.config)
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(self.copies())
        self.assertTrue(result["destinations"]["one"]["blocked"])

    def test_adopt_uses_approval_then_records_pending_and_remote_only(self):
        self.assertEqual(self.service.parity(self.destinations, 200)["exit_code"], 0)
        (self.local / "new").write_bytes(b"new")
        self.change(content=b"different size")
        for root in self.transport.roots.values():
            (root / "photos/remote-only").write_bytes(b"keep")
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        for dest in result["destinations"].values():
            summary = dest["sources"]["photos"]
            self.assertEqual((summary["matched"], summary["local_only"], summary["size_mismatch"], summary["remote_only"]), (0, 1, 1, 1))
        self.assertEqual(self.service.plan(self.destinations)["destinations"]["one"]["planned"], 2)
        self.assertFalse(self.copies())

    def test_initial_adoption_validates_existing_intersection_with_local_only_files(self):
        (self.local / "new").write_bytes(b"not yet uploaded")
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        for dest in result["destinations"].values():
            pair = dest["sources"]["photos"]
            self.assertTrue(pair["parity_from_inventory"])
            self.assertEqual((pair["checked"], pair["passed"], pair["local_only"]), (1, 1, 1))
        self.assertFalse(self.copies())

    def test_initial_adoption_with_no_shared_file_does_not_grant_gate(self):
        for root in self.transport.roots.values():
            (root / "photos/existing.txt").unlink()
        self.assertEqual(self.service.adopt(self.destinations, "remote", 200)["exit_code"], 1)
        self.assertEqual(self.run_upload()["exit_code"], 1)
        self.assertFalse(self.copies())

    def test_failed_readoption_disables_upload_gate(self):
        self.adopt()
        self.transport.fail_list = True
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 1)
        self.change()
        self.assertEqual(self.run_upload()["exit_code"], 1)
        self.assertFalse(self.copies())

    def test_remote_readoption_marks_a_deleted_remote_file_pending(self):
        self.adopt()
        target = self.transport.roots["one"] / "photos/existing.txt"
        target.unlink()
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["sources"]["photos"]["local_only"], 1)
        plan = self.service.plan(self.destinations)
        self.assertEqual(plan["destinations"]["one"]["planned"], 1)
        self.assertEqual(plan["destinations"]["two"]["planned"], 0)
        self.assertFalse(self.copies())
        self.transport.calls.clear()
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual([call[1] for call in self.copies()], ["one"])
        self.assertEqual(target.read_bytes(), b"original")

    def test_remote_readoption_marks_a_resized_remote_file_pending(self):
        self.adopt()
        target = self.transport.roots["one"] / "photos/existing.txt"
        target.write_bytes(b"damaged")
        result = self.service.adopt(self.destinations, "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["sources"]["photos"]["size_mismatch"], 1)
        plan = self.service.plan(self.destinations)
        self.assertEqual(plan["destinations"]["one"]["planned"], 1)
        self.assertEqual(plan["destinations"]["two"]["planned"], 0)
        self.assertFalse(self.copies())
        self.transport.calls.clear()
        repaired = self.run_upload()
        self.assertEqual(repaired["exit_code"], 0, repaired)
        self.assertEqual([call[1] for call in self.copies()], ["one"])
        self.assertEqual(target.read_bytes(), b"original")

    def test_failed_parity_and_empty_source_do_not_grant_approval(self):
        (self.transport.roots["one"] / "photos/existing.txt").unlink()
        self.assertEqual(self.service.parity(self.destinations, 200)["exit_code"], 1)
        self.assertEqual(self.run_upload()["exit_code"], 1)
        (self.local / "existing.txt").unlink()
        result = self.service.parity(self.destinations, 200)
        self.assertEqual(result["exit_code"], 1)

    def test_missing_source_is_fatal_and_does_not_mark_files_missing(self):
        self.adopt()
        self.local.rename(self.base / "unmounted")
        with self.assertRaises(ScannerError):
            self.run_upload()
        self.assertEqual(self.db.conn.execute("SELECT present FROM file").fetchone()[0], 1)

    def test_device_change_is_detected_before_missing_inference(self):
        self.adopt()
        with self.db.conn:
            self.db.conn.execute("UPDATE source SET device=-1")
        with self.assertRaises(ScannerError):
            self.service.plan(self.destinations)
        self.assertEqual(self.db.conn.execute("SELECT present FROM file").fetchone()[0], 1)

    def test_recovery_replays_only_confirmed_unchanged_files(self):
        self.adopt()
        (self.local / "a").write_bytes(b"a")
        (self.local / "b").write_bytes(b"b")
        self.service.observe(self.destinations)
        self.db.persist_observation(self.config["sources"])
        dest = self.destinations[0]
        source = self.config["sources"][0]
        sig = fingerprint(self.config, source, dest, dest["maps"][0])
        rows = list(self.db.candidates(source, dest, sig))
        log = self.base / "interrupted.jsonl"
        run_id = self.db.start_run("run")
        begin_batch(self.service, run_id, source, dest, sig, rows, str(log))
        log.write_text(json.dumps({"level": "info", "msg": "Copied (new)", "object": "a"}) + "\n{truncated")
        self.assertEqual(self.service.recover(), 1)
        self.assertEqual(self.service.recover(), 0)
        remaining = list(self.db.candidates(source, dest, sig))
        self.assertEqual([r["rel_path"] for r in remaining], ["b"])

    def test_verify_reports_remote_damage_without_scheduling_upload(self):
        self.adopt()
        (self.transport.roots["one"] / "photos/existing.txt").unlink()
        result = self.service.verify(self.destinations, 100, 0)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(self.service.plan(self.destinations)["destinations"]["one"]["planned"], 0)
        self.assertEqual(self.run_upload()["exit_code"], 0)
        self.assertFalse(self.copies())

    def test_download_verifies_hash_even_when_size_matches(self):
        self.adopt()
        (self.transport.roots["one"] / "photos/existing.txt").write_bytes(b"CORRUPT!")
        result = self.service.verify(self.destinations, 100, 1)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["destinations"]["one"]["failed"], 1)
        self.assertEqual(result["destinations"]["two"]["downloaded"], 1)

    def verify_after_download_replacement(self, hook, protected=()):
        self.adopt()
        uploads = [tuple(row) for row in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")]
        original_download = self.transport.download
        original_open = open
        original_fdopen = os.fdopen
        protected_paths = {str(Path(path).resolve()) for path in protected}
        protected_inodes = {(Path(path).stat().st_dev, Path(path).stat().st_ino) for path in protected}

        def download(*args):
            original_download(*args)
            hook(Path(args[-1]))

        def guarded_open(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)) and os.path.realpath(path) in protected_paths:
                raise AssertionError("verification must not read an external file")
            return original_open(path, *args, **kwargs)

        def guarded_fdopen(descriptor, *args, **kwargs):
            metadata = os.fstat(descriptor)
            if (metadata.st_dev, metadata.st_ino) in protected_inodes:
                raise AssertionError("verification must not read an external file descriptor")
            return original_fdopen(descriptor, *args, **kwargs)

        def timeout_handler(*args):
            raise AssertionError("verification blocked on a replaced file")

        self.transport.download = download
        previous_handler = signal.signal(signal.SIGALRM, timeout_handler)
        signal.setitimer(signal.ITIMER_REAL, 2)
        started = time.monotonic()
        try:
            with mock.patch("builtins.open", side_effect=guarded_open), mock.patch.object(os, "fdopen", side_effect=guarded_fdopen):
                result = self.service.verify(self.destinations[:1], 100, 1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(result["exit_code"], 1, result)
        self.assertEqual(result["destinations"]["one"]["failed"], 1)
        self.assertEqual(result["destinations"]["one"]["passed"], 0)
        self.assertEqual(result["destinations"]["one"]["downloaded"], 0)
        self.assertEqual([tuple(row) for row in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")], uploads)

    def test_verify_rejects_a_local_symlink_created_after_the_initial_stat(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"original")

        def replace(target):
            local = self.local / "existing.txt"
            local.unlink()
            local.symlink_to(outside)

        self.verify_after_download_replacement(replace, protected=[outside])
        self.assertEqual(outside.read_bytes(), b"original")

    def test_verify_rejects_a_local_fifo_without_waiting_for_a_writer(self):
        def replace(target):
            local = self.local / "existing.txt"
            local.unlink()
            os.mkfifo(local)

        self.verify_after_download_replacement(replace)

    def test_verify_rejects_a_parent_directory_replaced_by_a_symlink(self):
        for root in [self.local] + [root / "photos" for root in self.transport.roots.values()]:
            (root / "folder").mkdir()
            (root / "existing.txt").rename(root / "folder/existing.txt")
        outside = self.base / "outside"
        outside.mkdir()
        external_file = outside / "existing.txt"
        external_file.write_bytes(b"original")

        def replace(target):
            local_parent = self.local / "folder"
            local_parent.rename(self.base / "old-folder")
            local_parent.symlink_to(outside, target_is_directory=True)

        self.verify_after_download_replacement(replace, protected=[external_file])

    def test_verify_rejects_a_download_replaced_by_a_symlink(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"original")

        def replace(target):
            target.unlink()
            target.symlink_to(outside)

        self.verify_after_download_replacement(replace, protected=[outside])

    def test_verify_rejects_a_download_replaced_by_a_fifo(self):
        def replace(target):
            target.unlink()
            os.mkfifo(target)

        self.verify_after_download_replacement(replace)

    def test_unchanged_size_and_mtime_is_documented_detection_limit(self):
        self.adopt()
        path = self.local / "existing.txt"
        old = path.stat()
        path.write_bytes(b"MODIFIED")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(self.service.plan(self.destinations)["destinations"]["one"]["planned"], 0)


if __name__ == "__main__":
    unittest.main()
