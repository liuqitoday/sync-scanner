"""Dashboard reads stay bounded and independent of backup and provider writes."""

import copy
import fcntl
import http.client
import json
import os
from pathlib import Path
import socket
import struct
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from sync_scanner.change_guard import ChangeGuard
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import LockBusy, ScannerError
from sync_scanner.retry import RetryState
from sync_scanner.runtime import RunArtifacts, RunLock
from sync_scanner.status import read_status
from sync_scanner.web import DashboardServer, access_token
from sync_scanner.web_data import Dashboard, WebError, read_file


class WebFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.base / "source").mkdir()
        (self.base / "source/photo.jpg").write_bytes(b"test photo")
        (self.base / "rclone.conf").write_text("[openlist]\ntype=webdav\nurl=http://127.0.0.1:1/dav\npass=private-marker\n")
        (self.base / "rclone.conf").chmod(0o600)
        self.raw = {"general": {"db": "state.db", "log_dir": "logs", "lock": "run.lock", "rclone_config": "rclone.conf"},
                    "sources": [{"name": "photos", "root": "source"}],
                    "destinations": [{"name": n, "remote": "openlist", "maps": [{"source": "photos", "remote_base": "/" + n}]} for n in ("A", "B", "C")],
                    "rotation": {"enabled": True, "start_date": "2026-11-23"}, "retry": {"enabled": True}}
        self.path = self.base / "config.json"
        self.path.write_text(json.dumps(self.raw))
        self.config = load_config(self.path)
        db = Manifest(self.base / "state.db", create=True)
        try:
            db.sync_config(self.config)
            with db.conn:
                info = (self.base / "source/photo.jpg").stat()
                db.conn.execute("""INSERT INTO file(source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen,present)
                                   VALUES(1,'photo.jpg',?,?,?,1,1,1)""", (info.st_size, info.st_mtime_ns, info.st_ino))
                db.conn.execute("UPDATE source_dest SET parity_at=1, adopted_at=1")
                row = db.conn.execute("SELECT * FROM file").fetchone()
                dest = self.config["destinations"][0]
                sig = fingerprint(self.config, self.config["sources"][0], dest, dest["maps"][0])
                db.mark_ok(row["id"], 1, sig, row["size"], row["mtime_ns"])
        finally:
            db.close()
        self.dashboard = Dashboard(self.path)

    def files(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.base.rglob("*") if p.is_file()}

    def payload(self):
        value = self.dashboard.config_view()
        return {"version": value["version"], "settings": copy.deepcopy(value["settings"])}

    def artifact(self, status=None):
        artifact = RunArtifacts(self.base / "logs", 100)
        artifact.progress("starting", command="run", destinations=["A"])
        if status:
            artifact.write_summary({"command": "run", "status": status, "exit_code": 0 if status == "ok" else 1,
                                    "started_at": time.time(), "finished_at": time.time(),
                                    "destinations": {"A": {"uploaded": 1, "bytes": 10}}})
        return artifact


class DashboardTests(WebFixture, unittest.TestCase):
    def test_only_destination_that_exhausted_budget_is_marked_partial(self):
        self.artifact().write_summary({"command": "run", "status": "budget_exhausted", "exit_code": 8,
            "finished_at": 20, "destinations": {
                "A": {"planned": 1, "uploaded": 1, "remaining": 0, "budget_exhausted": False},
                "B": {"planned": 1, "uploaded": 0, "remaining": 1, "budget_exhausted": True}}})
        data = self.dashboard.snapshot()["destination_history"]
        self.assertEqual(data["A"]["backup"]["status"], "ok")
        self.assertEqual(data["A"]["success"]["outcome"], "success")
        self.assertEqual(data["B"]["backup"]["status"], "budget_exhausted")
        self.assertEqual(data["B"]["backup"]["outcome"], "partial")
        self.assertNotIn("success", data["B"])

    def test_verification_aborted_before_counts_uses_selected_destinations(self):
        self.artifact().write_summary({"command": "verify", "status": "failed", "exit_code": 4,
            "finished_at": 21, "error": "校验未完成", "rotation": {"selected_destinations": ["C"]}})
        data = self.dashboard.snapshot()["destination_history"]
        self.assertEqual(data["C"]["verification"]["result"], "failed")
        self.assertEqual(data["C"]["verification"]["error"], "校验未完成")
        self.assertNotIn("checked", data["C"]["verification"])

    def test_backup_and_verification_are_independent_per_destination(self):
        self.artifact().write_summary({"command": "verify", "status": "failed", "exit_code": 1, "finished_at": 20,
            "destinations": {"A": {"checked": 2, "passed": 1, "downloaded": 1, "failed": 1,
                                    "errors": ["photo.jpg: 远端不存在或 size 不符"]},
                             "B": {"checked": 1, "passed": 1, "downloaded": 0, "failed": 0}}})
        self.artifact("ok")
        data = self.dashboard.snapshot()["destination_history"]
        self.assertEqual(data["A"]["backup"]["outcome"], "success")
        self.assertEqual(data["A"]["verification"]["result"], "failed")
        self.assertEqual(data["A"]["verification"]["downloaded"], 1)
        self.assertIn("photo.jpg", data["A"]["verification_issue"]["error"])
        self.assertEqual(data["B"]["verification"]["result"], "passed")
        self.assertNotIn("verification_issue", data["B"])
        self.assertEqual(data["C"], {})

    def test_old_verification_issue_survives_log_cleanup_and_later_sample(self):
        database = Manifest(self.base / "state.db")
        try:
            for stamp, failed in ((10, 1), (20, 0)):
                database.finish_run(database.start_run("verify"), {
                    "command": "verify", "status": "failed" if failed else "ok", "exit_code": failed,
                    "finished_at": stamp, "destinations": {"A": {"failed": failed, "checked": 1,
                    "passed": 1 - failed, "downloaded": 0, "errors": ["photo.jpg: size 不符"] if failed else []}}})
        finally:
            database.close()
        before = self.files()
        snapshot = self.dashboard.snapshot()
        self.assertEqual(before, self.files())
        self.assertEqual(snapshot["history"], [])
        evidence = snapshot["destination_history"]["A"]
        self.assertIsNone(evidence["verification"]["id"])
        self.assertEqual(evidence["verification"]["result"], "passed")
        self.assertEqual(evidence["verification_issue"]["time"], 10)

    def test_snapshot_is_readonly_cached_and_keeps_destinations_independent(self):
        before = self.files()
        with mock.patch.object(Manifest, "observe", side_effect=AssertionError("source scan")), \
                mock.patch("sync_scanner.web_data.read_status", side_effect=read_status) as status:
            first = self.dashboard.snapshot()
            self.dashboard.stats_checked -= 100
            for _ in range(3):
                self.assertFalse(self.dashboard.snapshot()["stale"])
            self.assertEqual(status.call_count, 1)
        self.assertEqual(before, self.files())
        self.assertEqual([first["ledger"]["destinations"][n]["ok"] for n in ("A", "B", "C")], [1, 0, 0])
        self.assertEqual([first["ledger"]["destinations"][n]["pending"] for n in ("A", "B", "C")], [0, 1, 1])
        self.assertNotIn("private-marker", json.dumps(first))

    def test_active_writer_preserves_cached_counts_and_reads_live_progress(self):
        self.dashboard.snapshot()
        artifact = self.artifact()
        artifact.progress("uploading", destination="B", source="photos", batch=1, log_file="000001.rclone.jsonl")
        Path(artifact.path("000001.rclone.jsonl")).write_text(json.dumps({"stats": {"bytes": 123, "speed": 456, "transfers": 2}}) + "\n")
        db = Manifest(self.base / "state.db")
        try:
            with mock.patch("sync_scanner.web_data.Manifest", side_effect=AssertionError("must not open writer's ledger")):
                snapshot = self.dashboard.snapshot()
                fresh = Dashboard(self.path).snapshot()
            self.assertTrue(snapshot["busy"])
            self.assertTrue(snapshot["stale"])
            self.assertEqual(snapshot["current"]["stats"]["bytes"], 123)
            self.assertEqual(snapshot["current"]["activity"]["phase"], "uploading")
            self.assertIsNone(fresh["ledger"])
            self.assertTrue(fresh["current"]["running"])
        finally:
            db.close()

    def test_changed_ledger_refreshes_at_most_once_per_minute(self):
        self.dashboard.snapshot()
        db = Manifest(self.base / "state.db")
        with db.conn:
            db.conn.execute("UPDATE upload SET status='error'")
        db.close()
        self.assertEqual(self.dashboard.snapshot()["ledger"]["destinations"]["A"]["ok"], 1)
        self.dashboard.stats_checked -= 61
        self.assertEqual(self.dashboard.snapshot()["ledger"]["destinations"]["A"]["ok"], 0)
        self.assertFalse(self.dashboard.snapshot()["stale"])

    def test_crashed_wal_writer_invalidates_cached_counts_including_database_alias(self):
        database = self.base / "state.db"
        writer = """
import os
import sys
from sync_scanner.db import Manifest
db = Manifest(sys.argv[1])
with db.conn:
    db.conn.execute("UPDATE upload SET status='error'")
os._exit(0)
"""
        for alias in (False, True):
            with self.subTest(database_alias=alias):
                if alias:
                    (self.base / "alias.db").symlink_to(database)
                    self.raw["general"]["db"] = "alias.db"
                    self.path.write_text(json.dumps(self.raw))
                    self.dashboard = Dashboard(self.path)
                first = self.dashboard.snapshot()
                self.assertEqual(first["ledger"]["destinations"]["A"]["ok"], 1)
                metadata = database.stat()
                before = (metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)
                subprocess.run([sys.executable, "-c", writer, self.dashboard.config["general"]["db"]],
                               check=True, timeout=10)
                metadata = database.stat()
                self.assertEqual(before, (metadata.st_ino, metadata.st_size, metadata.st_mtime_ns))
                self.assertGreater(Path(str(database) + "-wal").stat().st_size, 0)
                if alias:
                    self.assertFalse((self.base / "alias.db-wal").exists())
                files = self.files()
                with mock.patch("sync_scanner.web_data.Manifest", side_effect=AssertionError("refresh too soon")):
                    immediate = self.dashboard.snapshot()
                self.assertFalse(immediate["busy"])
                self.assertTrue(immediate["stale"])
                self.assertEqual(immediate["ledger"]["destinations"]["A"]["ok"], 1)
                self.assertEqual(files, self.files())
                self.dashboard.stats_checked -= 61
                recovery = self.dashboard.snapshot()
                self.assertTrue(recovery["stale"])
                self.assertIn("WAL", recovery["note"])
                self.assertEqual(recovery["ledger"]["destinations"]["A"]["ok"], 1)
                self.assertEqual(files, self.files())
                # Recovery belongs to a writer, never a page refresh.
                Manifest(database).close()
                self.dashboard.stats_checked -= 61
                recovered = self.dashboard.snapshot()
                self.assertFalse(recovered["stale"])
                self.assertEqual(recovered["ledger"]["destinations"]["A"]["ok"], 0)
                self.assertEqual(recovered["note"], "")
                db = Manifest(database)
                try:
                    with db.conn:
                        db.conn.execute("UPDATE upload SET status='ok'")
                finally:
                    db.close()

    def test_expired_retry_updates_even_when_ledger_unchanged(self):
        db = Manifest(self.base / "state.db")
        with db.conn:
            RetryState(self.config, db).destination_failed(self.config["destinations"][1], {"kind": "transient", "reason": "HTTP 429"})
            db.conn.execute("UPDATE retry_destination SET next_retry_at=?", (time.time() + 10,))
        db.close()
        destination = self.dashboard.snapshot()["ledger"]["destinations"]["B"]
        self.assertEqual((destination["ready"], destination["retry_waiting"]), (1, 0))
        self.assertEqual(destination["retry_destination"]["state"], "waiting")
        self.dashboard.stats_checked -= 61
        with mock.patch("sync_scanner.web_data.read_status", side_effect=AssertionError("future retry must use cache")):
            self.dashboard.snapshot()
        with mock.patch("sync_scanner.retry.time.time", return_value=time.time() + 30):
            snapshot = self.dashboard.snapshot()
        destination = snapshot["ledger"]["destinations"]["B"]
        self.assertEqual((destination["ready"], destination["retry_waiting"]), (1, 0))
        self.assertEqual(destination["retry_destination"]["state"], "ready")

    def test_missing_ledger_does_not_create_one_or_hide_progress(self):
        (self.base / "state.db").unlink()
        before = self.files()
        result = self.dashboard.snapshot()
        self.assertIsNone(result["ledger"])
        self.assertIn("init", result["note"])
        self.assertEqual(before, self.files())

    def test_failed_statistics_keep_old_snapshot_and_release_reader(self):
        self.dashboard.snapshot()
        self.dashboard.stats_key = None
        self.dashboard.stats_checked -= 61
        with mock.patch("sync_scanner.web_data.read_status", side_effect=sqlite3.OperationalError("interrupted")):
            result = self.dashboard.snapshot()
        self.assertIsNotNone(result["ledger"])
        self.assertTrue(result["stale"])
        self.assertIn("interrupted", self.dashboard.snapshot()["note"])
        Manifest(self.base / "state.db").close()

    def test_log_tail_is_bounded_and_provider_body_is_not_exposed(self):
        artifact = self.artifact("failed")
        lines = [json.dumps({"msg": "Copied", "object": "old-event"})] * 4000
        lines += [json.dumps({"msg": "Copied (new)", "object": "照片%d.jpg" % i}) for i in range(45)]
        lines += [json.dumps({"level": "error", "msg": "HTTP 429 https://provider.invalid/?token=secret-body", "object": "retry.jpg"}),
                  '{"stats":{"speed":NaN}}', '{"stats":' + '[' * 2000 + '0' + ']' * 2000 + '}', '{"partial":']
        Path(artifact.path("000001.rclone.jsonl")).write_text("\n".join(lines))
        detail = self.dashboard.run_detail(artifact.run_dir.name)
        self.assertEqual(len(detail["events"]), 50)
        self.assertEqual(detail["event_total"], 4046)
        self.assertEqual((detail["event_page"], detail["event_pages"]), (1, 81))
        self.assertEqual(detail["events"][-1]["message"], "HTTP 429")
        self.assertNotIn("secret-body", json.dumps(detail))
        self.assertNotIn("provider.invalid", json.dumps(detail))
        self.assertLessEqual(len(read_file(artifact.path("000001.rclone.jsonl"), 64 * 1024, tail=True)), 64 * 1024)

    def test_run_detail_includes_complete_destination_metrics_and_delete_events(self):
        artifact = self.artifact()
        artifact.write_summary({
            "command": "run", "status": "budget_exhausted", "exit_code": 8,
            "started_at": time.time() - 20, "finished_at": time.time(), "elapsed": 20,
            "recovered": 1, "scanned": 10, "new_count": 3, "changed_count": 1, "missing_count": 2,
            "sources": {"photos": {"files": 10, "skipped": 1, "directories": 2, "errors": 0, "elapsed": 1.5}},
            "destinations": {"A": {
                "planned": 4, "planned_bytes": 1234, "uploaded": 3, "bytes": 1000, "failed": 1,
                "deferred": 1, "remaining": 1, "deleted": 2, "delete_failed": 0,
                "delete_deferred": 0, "retries": 1, "retry_batches": 1,
                "errors": ["a: test error"],
                "sources": {"photos": {"planned": 4, "bytes": 1234, "retries": 1, "ready": True, "missing": 2}},
                "retry_files": [{"path": "a", "state": "waiting", "attempts": 1, "reason": "HTTP 500"}],
            }},
            "change_guard": {"enabled": True, "latched": False, "blocked": False,
                             "sources": {"photos": {"baseline_files": 10, "current_files": 10, "changed": 1, "missing": 2, "new": 0, "affected": 3, "ratio": 0.3}},
                             "reasons": []},
            "warnings": ["warning"],
        })
        Path(artifact.path("000001.rclone.jsonl")).write_text(
            json.dumps({"level": "info", "msg": "Copied (replaced existing)", "object": "a"}) + "\n"
            + json.dumps({"stats": {"bytes": 1000, "speed": 50}}) + "\n")
        Path(artifact.path("delete-A-000001.rclone.jsonl")).write_text(
            json.dumps({"level": "info", "msg": "Deleted", "object": "b"}) + "\n")
        detail = self.dashboard.run_detail(artifact.run_dir.name)
        summary = detail["summary"]
        self.assertEqual((summary["outcome"], summary["severity"]), ("partial", "warning"))
        history = self.dashboard.history()[0]
        self.assertEqual((history["outcome"], history["severity"]), ("partial", "warning"))
        self.assertEqual(summary["scanned"], 10)
        self.assertEqual(summary["sources"]["photos"]["errors_count"], 0)
        destination = summary["destinations"]["A"]
        self.assertEqual((destination["planned_bytes"], destination["deleted"], destination["delete_failed"]), (1234, 2, 0))
        self.assertEqual(destination["sources"]["photos"]["planned"], 4)
        self.assertEqual(destination["retry_files"][0]["state"], "waiting")
        self.assertEqual({event["message"] for event in detail["events"]}, {"文件传输成功", "已删除远端副本"})
        self.assertEqual(len(detail["events"]), 2)
        self.assertEqual((detail["event_total"], detail["event_page"], detail["event_pages"]), (2, 1, 1))

    def test_run_detail_events_are_paginated_newest_first(self):
        artifact = self.artifact()
        lines = [json.dumps({"level": "info", "msg": "Copied (new)", "object": "%03d.jpg" % i}) for i in range(120)]
        Path(artifact.path("000001.rclone.jsonl")).write_text("\n".join(lines) + "\n")
        first = self.dashboard.run_detail(artifact.run_dir.name, event_page=1)
        second = self.dashboard.run_detail(artifact.run_dir.name, event_page=2)
        third = self.dashboard.run_detail(artifact.run_dir.name, event_page=3)
        self.assertEqual((first["event_total"], first["event_page"], first["event_pages"]), (120, 1, 3))
        self.assertEqual([event["path"] for event in first["events"]], ["%03d.jpg" % i for i in range(70, 120)])
        self.assertEqual([event["path"] for event in second["events"]], ["%03d.jpg" % i for i in range(20, 70)])
        self.assertEqual([event["path"] for event in third["events"]], ["%03d.jpg" % i for i in range(0, 20)])
        self.assertFalse(first["event_has_newer"])
        self.assertTrue(first["event_has_older"])
        self.assertTrue(second["event_has_newer"])
        self.assertTrue(second["event_has_older"])
        self.assertFalse(third["event_has_older"])
        self.assertEqual(self.dashboard.run_detail(artifact.run_dir.name, event_page=99)["event_page"], 3)

    def test_event_filter_searches_the_bounded_index_before_paging(self):
        artifact = self.artifact("ok")
        records = [{"level": "error", "object": "照片/ONE.jpg", "msg": "HTTP 413"},
                   {"msg": "Deleted", "object": "照片/one.jpg"}] + [{"msg": "Copied", "object": "two.jpg"}] * 56
        Path(artifact.path("000001.rclone.jsonl")).write_text("\n".join(map(json.dumps, records)))
        name = artifact.run_dir.name
        result = self.dashboard.run_detail(name, event_page=2, event_kind="error", event_path="照片/one")
        self.assertEqual((result["event_available"], result["event_total"], result["event_page"]), (58, 1, 1))
        self.assertEqual(result["events"][0]["message"], "HTTP 413")
        self.assertEqual(self.dashboard.run_detail(name, event_kind="deleted")["event_total"], 1)
        self.assertEqual(self.dashboard.run_detail(name, event_kind="ok")["event_total"], 56)
        self.assertEqual(self.dashboard.run_detail(name)["event_total"], 58)
        with self.assertRaises(WebError):
            self.dashboard.run_detail(name, event_kind="unknown")

    def test_history_is_limited_and_corrupt_summaries_do_not_break_page(self):
        for _ in range(52):
            self.artifact("ok")
        artifact = self.artifact()
        Path(artifact.path("summary.json")).write_text('{"destinations":null,"warnings":1,"change_guard":null}')
        history = self.dashboard.history()
        self.assertEqual(len(history), 50)
        self.assertEqual(history[0]["id"], artifact.run_dir.name)
        self.assertEqual(history[0]["destinations"], {})
        Path(artifact.path("summary.json")).write_text('{"truncated":')
        self.assertEqual(self.dashboard.run_detail(artifact.run_dir.name)["summary"]["destinations"], {})
        # Python 3.8 raises RecursionError for this nesting; newer decoders
        # accept it. Neither case may stop history or detail rendering.
        Path(artifact.path("summary.json")).write_text('{"warnings":' + '[' * 2000 + '0' + ']' * 2000 + '}')
        self.assertEqual(self.dashboard.run_detail(artifact.run_dir.name)["summary"]["warnings"], [])
        self.dashboard.history_at -= 6
        self.assertEqual(len(self.dashboard.history()), 50)

    def test_path_traversal_and_symlinks_are_rejected(self):
        artifact = self.artifact()
        for name in ("../config.json", "%2e%2e", artifact.run_dir.name + "/../"):
            with self.subTest(name=name), self.assertRaises(WebError):
                self.dashboard.run_detail(name)
        log = Path(artifact.path("000001.rclone.jsonl"))
        log.symlink_to(self.base / "rclone.conf")
        self.assertEqual(self.dashboard.run_detail(artifact.run_dir.name)["events"], [])
        link = self.base / "logs/20261123-020000-1-symlink"
        link.symlink_to(artifact.run_dir, target_is_directory=True)
        with self.assertRaises(WebError):
            self.dashboard.run_detail(link.name)
        self.assertEqual(len(self.dashboard.history()), 1)

    def test_config_view_exposes_blacklist_separately_from_standard_settings(self):
        self.raw["general"]["blacklist"] = ["photos/a.mov", "photos/b.zip"]
        self.path.write_text(json.dumps(self.raw))
        view = self.dashboard.config_view()
        self.assertEqual(view["blacklist"], ["photos/a.mov", "photos/b.zip"])
        self.assertNotIn("blacklist", view["settings"]["general"])

    def test_config_view_exposes_effective_values_and_destination_overrides(self):
        self.raw["general"].update({"bwlimit": "20M", "max_transfer": "2G", "timeout": "30m"})
        self.raw["change_guard"] = {"enabled": True}
        self.raw["destinations"][0]["bwlimit"] = "2M"
        self.raw["destinations"][0]["timeout"] = "10m"
        self.raw["destinations"][1].update(missing_policy="delete", confirm_delete=True)
        self.path.write_text(json.dumps(self.raw))
        view = self.dashboard.config_view()
        self.assertEqual(view["effective"]["general"]["bwlimit"], "20M")
        self.assertEqual(view["effective"]["general"]["max_transfer"], "2G")
        self.assertEqual(view["effective"]["general"]["timeout"], "30m")
        self.assertEqual(view["effective"]["destinations"][0]["bwlimit"], "2M")
        self.assertEqual(view["effective"]["destinations"][0]["timeout"], "10m")
        self.assertEqual(view["effective"]["destinations"][0]["overrides"], ["bwlimit", "timeout"])
        self.assertEqual(view["effective"]["destinations"][1]["bwlimit"], "20M")
        self.assertEqual(view["effective"]["destinations"][1]["timeout"], "30m")
        self.assertEqual(view["effective"]["destinations"][0]["missing_policy"], "keep")
        self.assertFalse(view["effective"]["destinations"][0]["confirm_delete"])
        self.assertEqual(view["effective"]["destinations"][1]["missing_policy"], "delete")
        self.assertTrue(view["effective"]["destinations"][1]["confirm_delete"])
        self.assertIn("timeout", view["settings"]["general"])

    def test_config_save_validates_and_backs_up_without_changing_mapping(self):
        before = self.path.read_bytes()
        payload = self.payload()
        payload["settings"]["general"]["bwlimit"] = "500K"
        payload["settings"]["rotation"]["destinations"] = ["C", "A", "B"]
        value = self.dashboard.save_config(payload)
        self.assertEqual(Path(str(self.path) + ".web-backup").read_bytes(), before)
        raw = json.loads(self.path.read_text())
        self.assertEqual(raw["destinations"], self.raw["destinations"])
        self.assertEqual(raw["general"]["db"], "state.db")
        self.assertEqual(value["settings"]["general"]["bwlimit"], "500K")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(value["version"], payload["version"])
        with self.assertRaises(WebError) as error:
            self.dashboard.save_config(payload)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")

    def test_destination_limit_patch_inherits_and_preserves_unmentioned_limits(self):
        self.raw["destinations"][0].update(max_transfer="7G", timeout="7m")
        self.path.write_text(json.dumps(self.raw))
        payload = self.payload()
        payload["settings"]["general"]["contimeout"] = "40s"
        payload["destination_limits"] = {"A": {"bwlimit": "4M", "max_transfer": None}, "B": {"contimeout": "10s"}}
        saved = self.dashboard.save_config(payload)
        raw_destinations = json.loads(self.path.read_text())["destinations"]
        self.assertNotIn("max_transfer", raw_destinations[0])
        self.assertEqual(raw_destinations[0]["maps"], self.raw["destinations"][0]["maps"])
        self.assertEqual(raw_destinations[0]["timeout"], "7m")
        self.assertEqual(raw_destinations[2], self.raw["destinations"][2])
        self.assertEqual(saved["settings"]["general"]["contimeout"], "40s")
        effective = saved["effective"]["destinations"]
        self.assertEqual(effective[0]["bwlimit"], "4M")
        self.assertEqual(effective[0]["max_transfer"], saved["settings"]["general"]["max_transfer"])
        self.assertEqual(effective[0]["overrides"], ["bwlimit", "timeout"])
        self.assertEqual(effective[1]["contimeout"], "10s")
        with mock.patch.object(self.dashboard, "_rollback_candidate", side_effect=AssertionError("status tried to read backup")):
            self.assertEqual(self.dashboard.snapshot()["effective"], saved["effective"])

    def test_previous_client_preserves_unlisted_global_settings(self):
        unlisted = {"contimeout": "15s", "upload_order": "size_desc", "checkers": 3, "log_keep": 12}
        self.raw["general"].update(unlisted)
        self.path.write_text(json.dumps(self.raw))
        payload = self.payload()
        for key in unlisted:
            del payload["settings"]["general"][key]
        payload["settings"]["general"]["bwlimit"] = "900K"
        saved = self.dashboard.save_config(payload)
        self.assertEqual({key: saved["settings"]["general"][key] for key in unlisted}, unlisted)
        self.assertEqual(saved["settings"]["general"]["bwlimit"], "900K")

    def test_sparse_and_legacy_saves_preserve_implicit_defaults(self):
        old = self.dashboard.config_view()
        self.assertEqual(self.dashboard.save_config(self.payload())["version"], old["version"])
        self.assertFalse(self.dashboard.backup_path.exists())
        first = self.dashboard.save_config({"version": old["version"], "settings": {"general": {"bwlimit": "3M"}}})
        legacy = self.payload()
        legacy["settings"]["general"]["bwlimit"] = "4M"
        second = self.dashboard.save_config(legacy)
        self.assertNotEqual(first["version"], second["version"])
        expected = copy.deepcopy(self.raw)
        expected["general"]["bwlimit"] = "4M"
        self.assertEqual(json.loads(self.path.read_text()), expected)
        self.assertEqual(self.dashboard.snapshot()["config_version"], second["version"])
        expected["destinations"].append({"name": "D", "remote": "openlist", "maps": [{"source": "photos", "remote_base": "/D"}]})
        self.path.write_text(json.dumps(expected))
        self.assertEqual(self.dashboard.config_view()["settings"]["rotation"]["destinations"], ["A", "B", "C", "D"])

    def test_rollback_restores_implicit_rotation_after_explicit_reorder(self):
        self.dashboard.save_config({"version": self.payload()["version"], "settings": {"rotation": {"destinations": ["C", "B", "A"]}}})
        preview = self.dashboard.rollback_view()
        self.dashboard.rollback_config({key: preview[key] for key in ("version", "backup_version")})
        self.assertEqual(json.loads(self.path.read_text()), self.raw)

    def test_destination_only_save_and_rollback_leave_other_sections_implicit(self):
        saved = self.dashboard.save_config({"version": self.payload()["version"], "destination_limits": {"B": {"timeout": "2m"}}})
        expected = copy.deepcopy(self.raw)
        expected["destinations"][1]["timeout"] = "2m"
        self.assertEqual(json.loads(self.path.read_text()), expected)
        preview = self.dashboard.rollback_view()
        self.dashboard.rollback_config({"version": saved["version"], "backup_version": preview["backup_version"]})
        self.assertEqual(json.loads(self.path.read_text()), self.raw)

    def test_invalid_destination_limits_do_not_write_config_or_backup(self):
        before = self.path.read_bytes()
        for patch in (None, [], {"unknown": {}}, {"A": "1M"}, {"A": {"remote": "other"}},
                      {"A": {"missing_policy": "delete"}}, {"A": {"bwlimit": "0B"}}, {"B": {"contimeout": "0s"}}):
            with self.subTest(patch=patch), self.assertRaises(WebError):
                self.dashboard.save_config({**self.payload(), "destination_limits": patch})
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse(self.dashboard.backup_path.exists())

    def test_rollback_projects_editable_settings_onto_current_topology(self):
        self.raw["general"]["bwlimit"] = "5M"
        self.raw["destinations"][0]["timeout"] = "2m"
        self.raw["change_guard"] = {"enabled": True}
        self.path.write_text(json.dumps(self.raw))
        payload = self.payload()
        payload["settings"]["general"]["bwlimit"] = "300K"
        payload["destination_limits"] = {"A": {"timeout": None, "bwlimit": "1M"}}
        self.dashboard.save_config(payload)
        current = json.loads(self.path.read_text())
        current["general"].update(upload_order="size_desc", stale_lock_seconds=43200, rclone_config="changed.conf")
        current["general"]["blacklist"] = ["retired/example.jpg"]
        current["sources"][0]["exclude"] = ["*.tmp"]
        current["destinations"][0]["maps"][0]["remote_base"] = "/new-A"
        current["destinations"][1].update(missing_policy="delete", confirm_delete=True)
        current["destinations"].append({"name": "D", "remote": "openlist", "bwlimit": "8M",
                                        "maps": [{"source": "photos", "remote_base": "/D"}]})
        current["rotation"]["destinations"] = ["D", "A", "B", "C"]
        self.path.write_text(json.dumps(current))
        before = self.path.read_bytes()
        self.assertTrue(self.dashboard.config_view()["rollback_available"])
        preview = self.dashboard.rollback_view()
        self.assertEqual(set(preview), {"version", "backup_version", "settings", "destination_limits"})
        self.assertEqual(preview["destination_limits"], {"A": {"timeout": "2m", "bwlimit": None}})
        self.assertEqual(preview["settings"]["rotation"], load_config(self.path)["rotation"])
        self.assertNotIn("rclone_config", preview["settings"]["general"])
        self.assertNotIn("blacklist", preview["settings"]["general"])
        tokens = {key: preview[key] for key in ("version", "backup_version")}
        restored = self.dashboard.rollback_config(tokens)
        self.assertEqual(restored["settings"]["general"]["bwlimit"], "5M")
        updated = json.loads(self.path.read_text())
        self.assertEqual(updated["general"]["rclone_config"], "changed.conf")
        self.assertEqual(updated["general"]["stale_lock_seconds"], 43200)
        self.assertEqual(restored["settings"]["general"]["upload_order"], "path")
        self.assertNotIn("upload_order", updated["general"])
        self.assertEqual(updated["general"]["blacklist"], current["general"]["blacklist"])
        self.assertEqual(updated["sources"], current["sources"])
        self.assertEqual(updated["destinations"][1:], current["destinations"][1:])
        self.assertEqual(updated["destinations"][0]["maps"], current["destinations"][0]["maps"])
        self.assertEqual(updated["destinations"][0]["timeout"], "2m")
        self.assertNotIn("bwlimit", updated["destinations"][0])
        self.assertEqual(self.dashboard.backup_path.read_bytes(), before)

    def test_rollback_requires_a_compatible_editable_difference(self):
        self.assertFalse(self.dashboard.config_view()["rollback_available"])
        backup = copy.deepcopy(self.raw)
        backup["general"]["blacklist"] = ["photo.jpg"]
        for content in (b"[", json.dumps(backup).encode("utf-8")):
            self.dashboard.backup_path.write_bytes(content)
            self.assertFalse(self.dashboard.config_view()["rollback_available"])
            with self.assertRaises(WebError) as error:
                self.dashboard.rollback_view()
            self.assertEqual(error.exception.status, 404)
        backup["general"]["bwlimit"] = "1M"
        self.raw["change_guard"] = {"enabled": True}
        self.raw["destinations"][0].update(missing_policy="delete", confirm_delete=True)
        self.path.write_text(json.dumps(self.raw))
        self.dashboard.backup_path.write_text(json.dumps(backup))
        self.assertFalse(self.dashboard.config_view()["rollback_available"])

    def test_noop_save_preserves_the_previous_backup(self):
        payload = self.payload()
        payload["settings"]["general"]["bwlimit"] = "3M"
        first = self.dashboard.save_config(payload)
        backup_before = self.dashboard.backup_path.read_bytes()
        unchanged = self.dashboard.save_config(self.payload())
        self.assertEqual(unchanged["version"], first["version"])
        self.assertTrue(unchanged["rollback_available"])
        self.assertEqual(self.dashboard.backup_path.read_bytes(), backup_before)

    def test_publish_failure_preserves_current_config_and_existing_rollback(self):
        payload = self.payload()
        payload["settings"]["general"]["bwlimit"] = "3M"
        self.dashboard.save_config(payload)
        current = self.path.read_bytes()
        previous = self.dashboard.backup_path.read_bytes()
        payload = self.payload()
        payload["settings"]["general"]["bwlimit"] = "5M"
        real_replace = os.replace
        for failing_path in (self.path, self.dashboard.backup_path):
            def fail_publication(source, target):
                if Path(target) == failing_path:
                    raise OSError("injected publish failure")
                return real_replace(source, target)

            with self.subTest(path=failing_path), mock.patch("sync_scanner.web_data.os.replace", side_effect=fail_publication):
                with self.assertRaisesRegex(OSError, "injected publish failure"):
                    self.dashboard.save_config(payload)
                self.assertEqual(self.path.read_bytes(), current)
                self.assertEqual(self.dashboard.backup_path.read_bytes(), previous)
                self.assertTrue(self.dashboard.config_view()["rollback_available"])
                self.assertEqual(list(self.base.glob(".sync-scanner-config-*")), [])

    def test_invalid_or_unknown_settings_leave_original_and_backup_untouched(self):
        before = self.path.read_bytes()
        for section, key, value in (("general", "rclone", "/evil"), ("retry", "max_attempts", 0),
                                    ("change_guard", "max_affected_ratio", 2), ("rotation", "destinations", ["A"])):
            payload = self.payload()
            payload["settings"][section][key] = value
            with self.subTest(key=key), self.assertRaises(WebError):
                self.dashboard.save_config(payload)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse(Path(str(self.path) + ".web-backup").exists())

    def test_running_task_or_readonly_blocks_configuration_save(self):
        payload = self.payload()
        with RunLock(self.base / "run.lock"), self.assertRaises(LockBusy):
            self.dashboard.save_config(payload)
        # Manifest guards use the canonical database path, even if another
        # caller uses an alias and an unrelated run lock.
        (self.base / "alias.db").symlink_to(self.base / "state.db")
        self.raw["general"]["db"] = "alias.db"
        self.path.write_text(json.dumps(self.raw))
        payload = self.payload()
        db = Manifest(self.base / "state.db")
        try:
            self.assertTrue(self.dashboard.busy())
            with self.assertRaises(LockBusy):
                self.dashboard.save_config(payload)
        finally:
            db.close()
        with self.assertRaises(WebError) as error:
            Dashboard(self.path, readonly=True).save_config(payload)
        self.assertEqual(error.exception.status, 403)
        self.assertFalse(Path(str(self.path) + ".web-backup").exists())

    def test_token_is_private_persistent_and_cannot_collide_with_state(self):
        token_path = self.base / "token"
        token = access_token(token_path, self.config, self.path)
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(access_token(token_path, self.config, self.path), token)
        self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)
        for path in (self.path, Path(str(self.path) + ".web-backup"), self.base / "state.db.guard", self.base / "source/new-token", self.base / "logs/token"):
            with self.subTest(path=path), self.assertRaises(ScannerError):
                access_token(path, self.config, self.path)
        token_path.chmod(0o644)
        with self.assertRaises(ScannerError):
            access_token(token_path, self.config, self.path)

    def test_new_config_files_cannot_be_written_into_backup_source(self):
        path = self.base / "source/settings.json"
        raw = copy.deepcopy(self.raw)
        raw["general"] = self.config["general"]
        raw["sources"] = self.config["sources"]
        path.write_text(json.dumps(raw))
        dashboard = Dashboard(path)
        view = dashboard.config_view()
        with self.assertRaises(WebError):
            dashboard.save_config({"version": view["version"], "settings": view["settings"]})
        self.assertFalse(Path(str(path) + ".web-backup").exists())

    def test_writer_waits_for_short_reader_but_not_another_writer(self):
        guard = open(str(self.base / "state.db.guard"), "rb")
        fcntl.flock(guard, fcntl.LOCK_SH)
        timer = threading.Timer(0.15, guard.close)
        timer.start()
        try:
            Manifest(self.base / "state.db", wait_for_readers=2).close()
        finally:
            timer.join()
        writer = Manifest(self.base / "state.db")
        try:
            start = time.monotonic()
            with self.assertRaises(LockBusy):
                Manifest(self.base / "state.db", wait_for_readers=2)
            self.assertLess(time.monotonic() - start, 0.5)
        finally:
            writer.close()

    def test_progress_survives_partial_log_and_finishes_with_summary(self):
        artifact = self.artifact()
        artifact.progress("waiting", destination="A", next_retry_at=1234)
        current = self.dashboard.snapshot()["current"]
        self.assertEqual(current["activity"]["next_retry_at"], 1234)
        self.assertFalse(current["running"])
        self.assertEqual(self.dashboard.snapshot()["destination_history"]["A"]["backup"]["status"], "interrupted")
        artifact.write_summary({"command": "run", "status": "ok", "exit_code": 0})
        self.dashboard.history_at -= 6
        self.assertIsNone(self.dashboard.snapshot()["current"])
        self.assertEqual(json.loads(Path(artifact.path("activity.json")).read_text())["phase"], "finished")

    def test_new_lock_does_not_resume_old_unfinished_activity(self):
        old = self.artifact()
        old.progress("uploading", started_at=time.time() - 3600)
        with RunLock(self.config["general"]["lock"], 3600):
            snapshot = self.dashboard.snapshot()
            self.assertTrue(snapshot["busy"])
            self.assertFalse(snapshot["current"]["running"])
            self.assertEqual(snapshot["destination_history"]["A"]["backup"]["id"], old.run_dir.name)
            fresh = self.artifact()
            self.dashboard.history_at -= 6
            snapshot = self.dashboard.snapshot()
            self.assertTrue(snapshot["current"]["running"])
            self.assertEqual(snapshot["current"]["id"], fresh.run_dir.name)
            self.assertEqual(snapshot["destination_history"]["A"]["backup"]["id"], old.run_dir.name)


class HTTPTests(WebFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.token = "isolated-test-token-that-is-at-least-32-characters"
        self.server = DashboardServer(("127.0.0.1", 0), self.dashboard, self.token)
        thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True)
        thread.start()
        def close():
            self.server.shutdown()
            self.server.server_close()
            thread.join(2)
        self.addCleanup(close)
        self.origin = "http://127.0.0.1:%s" % self.server.server_port
        self.cookie = ""

    def request(self, path, payload=None, headers=None, raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        default = {"Cookie": self.cookie}
        post = payload is not None or raw is not None
        if post:
            default.update({"Origin": self.origin, "X-Scanner-Request": "1", "Content-Type": "application/json"})
        default.update(headers or {})
        body = raw if raw is not None else json.dumps(payload) if post else None
        try:
            connection.request("POST" if post else "GET", path, body=body, headers=default)
            response = connection.getresponse()
            data = response.read()
            return response.status, dict(response.getheaders()), data
        finally:
            connection.close()

    def login(self):
        status, headers, _ = self.request("/api/login", {"token": self.token})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn("HttpOnly; SameSite=Strict", headers["Set-Cookie"])

    def seed_deletion_candidates(self):
        self.raw["general"]["blacklist"] = ["retired/protected.jpg"]
        self.raw["change_guard"] = {"enabled": True}
        self.path.write_text(json.dumps(self.raw))
        config = load_config(self.path)
        source = config["sources"][0]
        destination = config["destinations"][0]
        mapped_signature = fingerprint(config, source, destination, destination["maps"][0])
        manifest = Manifest(self.base / "state.db")
        try:
            source_id, destination_id = manifest.ids(source["name"], destination["name"])
            with manifest.conn:
                manifest.conn.execute("INSERT INTO guard_baseline VALUES(?,?,?)",
                                      (source_id, ChangeGuard.identity(source), time.time()))
                for path, signature, uploaded, status in (
                    ("retired/eligible.jpg", mapped_signature, True, "missing"),
                    ("retired/protected.jpg", mapped_signature, True, "missing"),
                    ("retired/already-deleted.jpg", mapped_signature, True, "deleted"),
                    ("retired/old-mapping.jpg", "obsolete-signature", True, "missing"),
                    ("retired/never-uploaded.jpg", mapped_signature, False, "missing"),
                ):
                    inserted = manifest.conn.execute("""INSERT INTO file(
                        source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen,present)
                        VALUES(?,?,11,1,1,1,1,0)""", (source_id, path))
                    if uploaded:
                        manifest.mark_ok(inserted.lastrowid, destination_id, signature, 11, 1)
                        manifest.conn.execute("UPDATE upload SET status=? WHERE file_id=? AND dest_id=?",
                                              (status, inserted.lastrowid, destination_id))
        finally:
            manifest.close()

    def deletion_preview(self, destination="A"):
        status, _, body = self.request("/api/config/deletion-policy?destination=" + destination)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def deletion_confirmation(self):
        preview = self.deletion_preview()
        self.assertTrue(preview["preview_token"], preview)
        return {"destination": "A", "version": preview["version"], "policy": "delete",
                "preview_token": preview["preview_token"], "confirmation": "A"}

    def test_authentication_static_assets_session_and_logout(self):
        for path in ("/api/status", "/api/config", "/api/runs/anything"):
            self.assertEqual(self.request(path)[0], 401)
        for path in ("/", "/app.js", "/style.css"):
            status, headers, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertGreater(len(body), 100)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            self.assertNotIn(b"private-marker", body)
        self.login()
        result = self.request("/api/status")
        self.assertEqual(result[0], 200)
        self.assertEqual(len(json.loads(result[2])["destinations"]), 3)
        artifact = self.artifact()
        Path(artifact.path("000001.rclone.jsonl")).write_text(
            json.dumps({"level": "info", "msg": "Copied (new)", "object": "a"}) + "\n")
        status, _, body = self.request("/api/runs/%s?event_page=1" % artifact.run_dir.name)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["event_page"], 1)
        status, _, body = self.request("/api/runs/%s?event_kind=error&event_path=A" % artifact.run_dir.name)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["event_total"], 0)
        self.assertEqual(json.loads(body)["event_available"], 1)
        self.assertEqual(self.request("/api/runs/%s?event_kind=unknown" % artifact.run_dir.name)[0], 400)
        self.assertEqual(self.request("/api/runs/%s?event_page=0" % artifact.run_dir.name)[0], 400)
        self.assertEqual(self.request("/api/logout", {})[0], 200)
        self.assertEqual(self.request("/api/status")[0], 401)

    def test_cross_site_host_and_csrf_rejected(self):
        self.login()
        for headers in ({"Host": "evil.invalid:%d" % self.server.server_port}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request("/api/status", headers=headers)[0], 403)
        for headers in ({"Origin": "http://evil.invalid"}, {"X-Scanner-Request": ""}):
            self.assertEqual(self.request("/api/config", self.payload(), headers=headers)[0], 403)

    def test_login_throttling_and_expired_sessions(self):
        self.assertEqual(self.request("/api/login", {"token": "incorrect"})[0], 401)
        self.assertEqual(self.request("/api/login", {"token": self.token})[0], 429)
        self.server.login_after = 0
        self.login()
        self.server.sessions = {k: 0 for k in self.server.sessions}
        self.assertEqual(self.request("/api/status")[0], 401)

    def test_session_stays_available_when_config_is_invalid(self):
        self.assertEqual(self.request("/api/session")[0], 401)
        self.login()
        self.path.write_text("{")
        self.assertEqual(self.request("/api/config")[0], 400)
        status, _, data = self.request("/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"authenticated": True})

    def test_config_contract_conflicts_readonly_and_bad_request_sizes(self):
        self.login()
        _, _, data = self.request("/api/config")
        config = json.loads(data)
        payload = {"version": config["version"], "settings": config["settings"]}
        payload["settings"]["general"]["bwlimit"] = "4M"
        self.assertEqual(self.request("/api/config", payload)[0], 200)
        status, _, data = self.request("/api/config", payload)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(data)["code"], "VERSION_CONFLICT")
        with RunLock(self.base / "run.lock"):
            status, _, data = self.request("/api/config", self.payload())
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(data)["code"], "TASK_BUSY")
        self.dashboard.readonly = True
        self.assertEqual(self.request("/api/config", payload)[0], 403)
        self.assertEqual(self.request("/api/login", raw="{" + "x" * (128 * 1024))[0], 413)
        self.assertEqual(self.request("/api/login", raw='{"token":NaN}')[0], 400)
        self.assertEqual(self.request("/api/login", raw="{", headers={"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(self.request("/api/runs/../config.json")[0], 404)

    def test_config_patch_validation_returns_the_field_without_writing(self):
        self.login()
        before = self.path.read_bytes()
        version = self.payload()["version"]
        for patch, field in (({"settings": {"retry": {"max_attempts": 101}}}, "retry.max_attempts"),
                             ({"settings": {"general": {"upload_order": "largest"}}}, "general.upload_order"),
                             ({"settings": {"general": {"checkers": 0}}}, "general.checkers"),
                             ({"settings": {"general": {"log_keep": 2.5}}}, "general.log_keep"),
                             ({"settings": {"retry": {"max_delay": "1s"}}}, "retry.max_delay"),
                             ({"settings": {"change_guard": {"enabled": 0}}}, "change_guard.enabled"),
                             ({"settings": {"general": {"timeout": "一小时"}}}, "general.timeout"),
                             ({"destination_limits": {"A": {"timeout": "abc"}}}, "destination.A.timeout"),
                             ({"blacklist": ["../photo.jpg"]}, "general.blacklist")):
            with self.subTest(field=field):
                status, _, body = self.request("/api/config", {"version": version, **patch})
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["field"], field)
                self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

    def test_common_settings_round_trip_and_restore_implicit_defaults(self):
        self.login()
        status, _, body = self.request("/api/config")
        self.assertEqual(status, 200)
        initial = json.loads(body)
        changes = {"upload_order": "size_desc", "checkers": 4, "log_keep": 7}
        defaults = {"upload_order": "path", "checkers": 2, "log_keep": 30}
        self.assertEqual({key: initial["settings"]["general"][key] for key in changes}, defaults)
        status, _, body = self.request("/api/config", {"version": initial["version"], "settings": {"general": changes}})
        self.assertEqual(status, 200)
        saved = json.loads(body)
        self.assertEqual({key: saved["settings"]["general"][key] for key in changes}, changes)
        runtime = load_config(self.path)["general"]
        self.assertEqual({key: runtime[key] for key in changes}, changes)
        self.assertEqual(json.loads(self.path.read_text()), {**self.raw, "general": {**self.raw["general"], **changes}})
        status, _, body = self.request("/api/config/rollback")
        self.assertEqual(status, 200)
        preview = json.loads(body)
        self.assertEqual({key: preview["settings"]["general"][key] for key in changes}, defaults)
        self.assertEqual(self.request("/api/config/rollback", {key: preview[key] for key in ("version", "backup_version")})[0], 200)
        self.assertEqual(json.loads(self.path.read_text()), self.raw)

    def test_config_rollback_contract_checks_both_versions_and_uses_same_guards(self):
        self.assertEqual(self.request("/api/config/rollback")[0], 401)
        self.login()
        self.assertEqual(self.request("/api/config/rollback")[0], 404)
        payload = self.payload()
        payload["destination_limits"] = {"A": {"bwlimit": "4M"}}
        self.assertEqual(self.request("/api/config", payload)[0], 200)
        status, _, data = self.request("/api/config/rollback")
        self.assertEqual(status, 200)
        preview = json.loads(data)
        self.assertEqual(preview["destination_limits"], {"A": {"bwlimit": None}})
        tokens = {key: preview[key] for key in ("version", "backup_version")}
        with RunLock(self.base / "run.lock"):
            status, _, data = self.request("/api/config/rollback", tokens)
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(data)["code"], "TASK_BUSY")
        for key in tokens:
            status, _, data = self.request("/api/config/rollback", {**tokens, key: "outdated"})
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(data)["code"], "VERSION_CONFLICT")
        self.dashboard.readonly = True
        self.assertEqual(self.request("/api/config/rollback", tokens)[0], 403)
        self.assertFalse(json.loads(self.request("/api/config")[2])["rollback_available"])
        self.dashboard.readonly = False
        status, _, data = self.request("/api/config/rollback", tokens)
        self.assertEqual(status, 200)
        self.assertNotIn("bwlimit", json.loads(data)["destinations"][0])

    def test_blacklist_patch_is_scoped_validated_and_preserved_by_legacy_save(self):
        self.raw["general"]["blacklist"] = ["retired/old.jpg"]
        self.path.write_text(json.dumps(self.raw))
        self.login()
        before = self.path.read_bytes()
        version = self.payload()["version"]
        invalid_changes = [{"blacklist": invalid} for invalid in
                           (None, "retired/file.jpg", ["../escape.jpg"], ["/absolute.jpg"], ["dir\\file.jpg"], [7])]
        invalid_changes.extend(({"blacklist": ["valid.jpg"], "destinations": []},
                                {"blacklist": ["valid.jpg"], "sources": []},
                                {"blacklist": ["valid.jpg"], "general": {"lock": "other.lock"}}))
        for invalid in invalid_changes:
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("/api/config", {"version": version, **invalid})[0], 400)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.dashboard.backup_path.exists())

        oversized = {"version": version, "blacklist": ["retired/%d.jpg" % index for index in range(901)]}
        self.assertEqual(self.request("/api/config", oversized)[0], 400)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

        replacement = ["retired/new copy.jpg", "相册/原图.jpg"]
        status, _, body = self.request("/api/config", {"version": version, "blacklist": [*replacement, replacement[0]]})
        self.assertEqual(status, 200, body)
        view = json.loads(body)
        self.assertEqual(view["blacklist"], replacement)
        self.assertEqual(self.dashboard.backup_path.read_bytes(), before)
        updated = json.loads(self.path.read_text())
        self.assertEqual(updated, {**self.raw, "general": {**self.raw["general"], "blacklist": replacement}})
        self.assertFalse(view["rollback_available"])

        legacy = {"version": view["version"], "settings": view["settings"]}
        del legacy["settings"]["general"]["contimeout"]
        legacy["settings"]["general"]["bwlimit"] = "900K"
        status, _, body = self.request("/api/config", legacy)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["blacklist"], replacement)
        status, _, body = self.request("/api/config", {"version": json.loads(body)["version"], "blacklist": []})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["blacklist"], [])

    def test_deletion_preview_filters_ledger_evidence_and_changes_only_config(self):
        self.seed_deletion_candidates()
        endpoint = "/api/config/deletion-policy"
        self.assertEqual(self.request(endpoint + "?destination=A")[0], 401)
        self.assertEqual(self.request(endpoint, {"destination": "A", "version": "old", "policy": "keep"})[0], 401)
        self.login()
        before = self.files()
        with mock.patch.object(Manifest, "observe", side_effect=AssertionError("scan not allowed")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process launch not allowed")):
            view = self.deletion_preview()
            self.assertEqual(view["destination"], "A")
            self.assertEqual(view["policy"], "keep")
            self.assertTrue(view["guard_enabled"])
            self.assertFalse(view["blocking_reason"])
            self.assertEqual(view["preview"], {"count": 1, "examples": [{"source": "photos", "path": "retired/eligible.jpg"}]})
            self.assertNotIn("private-marker", json.dumps(view))
            self.assertEqual(self.deletion_preview("B")["preview"], {"count": 0, "examples": []})
            self.assertEqual(self.files(), before)
            payload = {"destination": "A", "version": view["version"], "policy": "delete",
                       "preview_token": view["preview_token"], "confirmation": "A"}
            self.assertTrue(payload["preview_token"])
            self.assertEqual(self.request(endpoint, payload, headers={"Origin": "http://evil.invalid"})[0], 403)
            status, _, body = self.request(endpoint, payload)
            self.assertEqual(status, 200, body)
            saved = json.loads(body)
            self.assertEqual(json.loads(self.path.read_text()), {**self.raw, "destinations": [
                {**self.raw["destinations"][0], "missing_policy": "delete", "confirm_delete": True},
                *self.raw["destinations"][1:],
            ]})
            self.assertEqual(self.dashboard.backup_path.read_bytes(), before[str(self.path)][1])
            self.assertFalse(saved["rollback_available"])
            status, _, body = self.request(endpoint, {"destination": "A", "version": saved["version"], "policy": "keep"})
            self.assertEqual(status, 200, body)
            self.assertEqual(self.deletion_preview()["policy"], "keep")
            self.assertFalse(load_config(self.path)["destinations"][0]["confirm_delete"])
        ignored = {str(self.path), str(self.dashboard.backup_path), str(self.base / "run.lock")}
        self.assertEqual({path: data for path, data in self.files().items() if path not in ignored},
                         {path: data for path, data in before.items() if path not in ignored})

    def test_deletion_enable_requires_fresh_token_exact_name_and_same_version(self):
        self.seed_deletion_candidates()
        self.login()
        endpoint = "/api/config/deletion-policy"
        before = self.path.read_bytes()
        for override in ({}, {"preview_token": "unissued"}, {"confirmation": "a"},
                         {"destination": "B", "confirmation": "B"}):
            with self.subTest(override=override):
                payload = {**self.deletion_confirmation(), **override}
                if not override:
                    del payload["preview_token"]
                self.assertIn(self.request(endpoint, payload)[0], (400, 409))
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.dashboard.backup_path.exists())

        payload = self.deletion_confirmation()
        with mock.patch("sync_scanner.web_data.time.monotonic", return_value=time.monotonic() + 121):
            status, _, body = self.request(endpoint, payload)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["code"], "PREVIEW_STALE")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

        payload = self.deletion_confirmation()
        manifest = Manifest(self.base / "state.db")
        try:
            with manifest.conn:
                manifest.conn.execute("UPDATE file SET present=1 WHERE rel_path='retired/eligible.jpg'")
        finally:
            manifest.close()
        status, _, body = self.request(endpoint, payload)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["code"], "PREVIEW_STALE")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

        payload = self.deletion_confirmation()
        self.raw["general"]["bwlimit"] = "17M"
        self.path.write_text(json.dumps(self.raw))
        before = self.path.read_bytes()
        status, _, body = self.request(endpoint, payload)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["code"], "VERSION_CONFLICT")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

    def test_deletion_policy_respects_guard_mapping_busy_and_readonly(self):
        self.seed_deletion_candidates()
        self.login()
        endpoint = "/api/config/deletion-policy"
        before = self.path.read_bytes()
        payload = self.deletion_confirmation()
        with RunLock(self.base / "run.lock"):
            self.assertTrue(self.deletion_preview()["busy"])
            status, _, body = self.request(endpoint, payload)
            self.assertEqual(status, 409, body)
            self.assertEqual(json.loads(body)["code"], "TASK_BUSY")
        self.dashboard.readonly = True
        self.assertTrue(self.deletion_preview()["readonly"])
        self.assertEqual(self.request(endpoint, payload)[0], 403)
        self.assertEqual(self.request(endpoint, {"destination": "A", "version": payload["version"], "policy": "keep"})[0], 403)
        self.dashboard.readonly = False
        self.assertEqual(self.path.read_bytes(), before)

        payload = self.deletion_confirmation()
        remote = self.base / "rclone.conf"
        original_remote = remote.read_text()
        remote.write_text(original_remote.replace("127.0.0.1:1/dav", "127.0.0.1:2/dav"))
        blocked = self.deletion_preview()
        self.assertEqual(blocked["version"], payload["version"])
        self.assertTrue(blocked["blocking_reason"])
        self.assertIsNone(blocked["preview_token"])
        self.assertIn(self.request(endpoint, payload)[0], (400, 409))
        self.assertEqual(self.path.read_bytes(), before)

        remote.write_text(original_remote)
        self.raw["change_guard"]["enabled"] = False
        self.path.write_text(json.dumps(self.raw))
        before = self.path.read_bytes()
        blocked = self.deletion_preview()
        self.assertFalse(blocked["guard_enabled"])
        self.assertTrue(blocked["blocking_reason"])
        self.assertIsNone(blocked["preview_token"])
        self.assertIn(self.request(endpoint, {**payload, "version": blocked["version"]})[0], (400, 409))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.dashboard.backup_path.exists())

    def test_deletion_preview_is_unavailable_during_hold_or_without_baseline(self):
        self.seed_deletion_candidates()
        self.login()
        endpoint = "/api/config/deletion-policy"
        status, _, body = self.request(endpoint, self.deletion_confirmation())
        self.assertEqual(status, 200, body)
        saved = json.loads(body)

        manifest = Manifest(self.base / "state.db")
        try:
            guard = ChangeGuard(load_config(self.path), manifest)
            guard.latch({"blocked": True, "reasons": ["simulated anomaly"], "sources": {}, "approval_token": None})
            hold = guard.hold()
            self.assertIsNotNone(hold)
        finally:
            manifest.close()

        status, _, body = self.request(endpoint, {"destination": "A", "version": saved["version"], "policy": "keep"})
        self.assertEqual(status, 200, body)
        before = self.path.read_bytes()
        blocked = self.deletion_preview()
        self.assertEqual(blocked["policy"], "keep")
        self.assertTrue(blocked["guard_enabled"])
        self.assertTrue(blocked["blocking_reason"])
        self.assertIsNone(blocked["preview"])
        self.assertIsNone(blocked["preview_token"])

        manifest = Manifest(self.base / "state.db")
        try:
            self.assertEqual(ChangeGuard(load_config(self.path), manifest).hold(), hold)
            with manifest.conn:
                manifest.conn.execute("DELETE FROM guard_hold")
                manifest.conn.execute("DELETE FROM guard_baseline")
        finally:
            manifest.close()

        blocked = self.deletion_preview()
        self.assertTrue(blocked["guard_enabled"])
        self.assertTrue(blocked["blocking_reason"])
        self.assertIsNone(blocked["preview"])
        self.assertIsNone(blocked["preview_token"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_slow_request_headers_release_the_single_worker_at_total_deadline(self):
        self.server.request_timeout = 0.3
        connection = socket.create_connection(self.server.server_address)
        connection.settimeout(1)
        self.addCleanup(connection.close)
        # Each fragment is within the idle timeout, but the whole request is
        # not. An idle-only socket timeout would leave the worker occupied.
        connection.sendall(b"G")
        time.sleep(0.12)
        connection.sendall(b"E")
        time.sleep(0.12)
        connection.sendall(b"T")
        started = time.monotonic()
        self.assertEqual(self.request("/")[0], 200)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(connection.recv(1), b"")

    def test_slow_request_body_shares_the_header_deadline(self):
        self.server.request_timeout = 0.3
        connection = socket.create_connection(self.server.server_address)
        connection.settimeout(1)
        self.addCleanup(connection.close)
        headers = ("POST /api/login HTTP/1.0\r\nHost: 127.0.0.1:%s\r\n"
                   "Origin: %s\r\nX-Scanner-Request: 1\r\nContent-Type: application/json\r\n"
                   "Content-Length: 100\r\n" % (self.server.server_port, self.origin)).encode()
        connection.sendall(headers)
        time.sleep(0.12)
        connection.sendall(b"\r\n{")
        time.sleep(0.12)
        connection.sendall(b'"')
        started = time.monotonic()
        self.assertEqual(self.request("/")[0], 200)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIn(b"408 Request Timeout", connection.recv(4096))

    def test_input_deadline_does_not_limit_a_completed_request_computation(self):
        self.login()
        self.server.request_timeout = 0.1
        snapshot = self.dashboard.snapshot()
        def slow_snapshot():
            time.sleep(0.2)
            return snapshot
        with mock.patch.object(self.dashboard, "snapshot", side_effect=slow_snapshot):
            self.assertEqual(self.request("/api/status")[0], 200)

    def test_bad_json_and_reset_connections_do_not_emit_server_tracebacks(self):
        with mock.patch.object(self.server, "handle_error") as error:
            # Older JSON decoders reject deep nesting; newer decoders accept
            # this JSON but the array is still not a login payload.
            self.assertIn(self.request("/api/login", raw="[" * 2000 + "]" * 2000)[0], (400, 401))
            connection = socket.create_connection(self.server.server_address)
            connection.sendall(b"GET /")
            # A reset before completing a request must also release the worker.
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            connection.close()
            self.assertEqual(self.request("/")[0], 200)
            self.assertFalse(error.called)

    def test_deep_local_config_returns_a_normal_error_and_recovers_after_fix(self):
        self.login()
        original = self.path.read_bytes()
        self.path.write_text('{"general":' + '[' * 2000 + '0' + ']' * 2000 + '}')
        with mock.patch.object(self.server, "handle_error") as error:
            status, _, body = self.request("/api/config")
            self.assertEqual(status, 400)
            self.assertIn("配置", json.loads(body)["error"])
            self.assertFalse(error.called)
        self.assertFalse(Path(str(self.path) + ".web-backup").exists())
        self.path.write_bytes(original)
        self.assertEqual(self.request("/api/config")[0], 200)


if __name__ == "__main__":
    unittest.main()
