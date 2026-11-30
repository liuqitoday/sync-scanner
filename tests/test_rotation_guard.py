"""Rotation and durable anomaly protection across three independent backups."""

import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.errors import ConfigError, ScannerError
from sync_scanner.rotation import select_for_command
from sync_scanner.runtime import RunArtifacts
from sync_scanner.service import Service
try:
    from test_workflows import FakeTransport
except ImportError:  # allow `python -m unittest tests.test_rotation_guard`
    from tests.test_workflows import FakeTransport


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.config = {"destinations": [{"name": n} for n in ("A", "B", "C")],
                       "rotation": {"enabled": True, "start_date": "2026-11-23", "utc_offset": "+08:00",
                                    "destinations": ["A", "B", "C"]}}

    def selected(self, when, command="run", requested=None):
        return select_for_command(self.config, command, requested, datetime.fromisoformat(when))

    def test_daily_cycle_same_day_retries_and_skipped_days(self):
        for when, expected in [("2026-11-23T00:01:00+08:00", "A"), ("2026-11-23T23:59:00+08:00", "A"),
                               ("2026-11-24T02:00:00+08:00", "B"), ("2026-11-25T02:00:00+08:00", "C"),
                               ("2026-11-26T02:00:00+08:00", "A"), ("2026-11-30T02:00:00+08:00", "B"),
                               ("2026-12-01T02:00:00+08:00", "C")]:
            with self.subTest(when=when):
                chosen, report = self.selected(when)
                self.assertEqual([d["name"] for d in chosen], [expected])
                self.assertEqual(report["selection"], "daily")

    def test_timezone_boundary_is_independent_of_host_timezone(self):
        self.assertEqual(self.selected("2026-11-23T15:59:59+00:00")[1]["scheduled_destination"], "A")
        self.assertEqual(self.selected("2026-11-23T16:00:00+00:00")[1]["scheduled_destination"], "B")

    def test_plan_matches_run_but_maintenance_commands_cover_all(self):
        when = "2026-11-24T02:00:00+08:00"
        self.assertEqual(self.selected(when, "plan"), self.selected(when, "run"))
        for command in ("init", "scan", "parity", "adopt", "verify", "status", "approve-changes"):
            self.assertEqual(len(self.selected(when, command)[0]), 3)

    def test_explicit_destination_overrides_rotation_only(self):
        chosen, info = self.selected("2026-11-24T02:00:00+08:00", requested="C")
        self.assertEqual(chosen, [{"name": "C"}])
        self.assertEqual(info["scheduled_destination"], "B")
        self.assertEqual(info["selection"], "explicit")
        with self.assertRaises(ConfigError):
            self.selected("2026-11-24T02:00:00+08:00", requested="unknown")

    def test_disabled_rotation_preserves_legacy_all_destination_behavior(self):
        self.config["rotation"]["enabled"] = False
        self.assertEqual(len(self.selected("2026-11-24T02:00:00+08:00")[0]), 3)

    def test_before_start_date_fails_daily_run_but_allows_initialization(self):
        with self.assertRaises(ConfigError):
            self.selected("2026-11-22T23:59:59+08:00")
        self.assertEqual(len(self.selected("2026-11-22T23:59:59+08:00", "adopt")[0]), 3)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.local = self.base / "local"
        self.local.mkdir()
        for i in range(30):
            (self.local / ("file%02d" % i)).write_bytes(b"original")
        self.roots = {name: self.base / name for name in ("A", "B", "C")}
        for root in self.roots.values():
            shutil.copytree(self.local, root / "source")
        conf = self.base / "rclone.conf"
        conf.write_text("\n".join("[%s]\ntype=webdav\nurl=http://localhost:8080" % name for name in self.roots))
        conf.chmod(0o600)
        self.raw = {"general": {"db": str(self.base / "state.db"), "log_dir": str(self.base / "logs"),
                                "lock": str(self.base / "lock"), "rclone_config": str(conf), "batch_size": 2},
                    "sources": [{"name": "source", "root": str(self.local)}],
                    "destinations": [{"name": name, "remote": name, "maps": [{"source": "source", "remote_base": "/source"}]} for name in self.roots],
                    "rotation": {"enabled": True, "start_date": "2026-11-23", "utc_offset": "+08:00"},
                    "change_guard": {"enabled": True, "max_affected_files": 3, "max_affected_ratio": 0.5, "min_affected_files": 2}}
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(self.raw))
        self.config = load_config(self.config_path)
        self.db = Manifest(self.config["general"]["db"], create=True)
        self.addCleanup(lambda: self.db.close())
        self.db.sync_config(self.config)
        self.transport = FakeTransport(self.roots)
        self.service = Service(self.config, self.db, self.transport, self.artifacts())

    def artifacts(self):
        return RunArtifacts(self.base / "logs", 30)

    def adopt(self):
        result = self.service.adopt(self.config["destinations"], "remote", 200)
        self.assertEqual(result["exit_code"], 0, result)
        self.transport.calls.clear()

    def change(self, count):
        for i in range(count):
            path = self.local / ("file%02d" % i)
            before = path.stat()
            path.write_bytes(b"modified")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000000))

    def day(self, offset):
        now = datetime(2026, 11, 23, 2, tzinfo=timezone(timedelta(hours=8))) + timedelta(days=offset)
        return select_for_command(self.config, "run", now=now)[0]

    def run_day(self, offset=0, **budgets):
        self.service.artifacts = self.artifacts()
        run_id = self.db.start_run("run")
        return self.service.run(self.day(offset), run_id, time.monotonic(), **budgets)

    def baseline(self):
        return [tuple(row) for row in self.db.conn.execute("SELECT * FROM guard_file ORDER BY source_id,rel_path")]

    def test_three_destinations_keep_distinct_existing_sets_and_rotate(self):
        self.assertEqual(self.service.parity(self.config["destinations"], 200)["exit_code"], 0)
        (self.roots["B"] / "source/file01").unlink()
        (self.roots["C"] / "source/file02").unlink()
        self.adopt()
        self.change(1)
        expected = [("A", 1), ("B", 2), ("C", 2)]
        for day, (name, count) in enumerate(expected):
            result = self.run_day(day)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(list(result["destinations"]), [name])
            self.assertEqual(result["destinations"][name]["uploaded"], count)
            self.assertEqual(self.run_day(day)["destinations"][name]["uploaded"], 0)
        self.assertEqual({call[1] for call in self.transport.calls if call[0] == "copy"}, {"A", "B", "C"})

    def test_scheduled_failure_never_falls_back_to_other_destinations(self):
        self.adopt()
        self.change(1)
        self.transport.fail_destinations.add("A")
        self.assertEqual(self.run_day()["exit_code"], 1)
        self.assertEqual(self.run_day()["exit_code"], 1)
        self.assertTrue(all(call[1] == "A" for call in self.transport.calls))
        self.assertEqual((self.roots["B"] / "source/file00").read_bytes(), b"original")

    def test_mass_changes_pause_before_any_remote_work_and_latch_across_days(self):
        self.adopt()
        original = self.baseline()
        self.change(4)
        preview = self.service.plan(self.day(0))
        self.assertEqual(preview["exit_code"], 5)
        self.assertFalse(preview["change_guard"]["latched"])
        first = self.run_day()
        self.assertEqual(first["exit_code"], 5)
        self.assertTrue(first["change_guard"]["latched"])
        self.assertEqual(first["destinations"]["A"]["uploaded"], 0)
        # Even restoring the originals doesn't automatically clear a latched pause.
        for sid, path, size, mtime in original:
            (self.local / path).write_bytes(b"original")
            os.utime(self.local / path, ns=(mtime, mtime))
        self.assertEqual(self.run_day(1)["exit_code"], 5)
        self.assertEqual(self.run_day(2)["exit_code"], 5)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.baseline(), original)

    def test_scan_and_readoption_cannot_acknowledge_anomaly(self):
        self.adopt()
        original = self.baseline()
        self.change(4)
        self.db.observe(self.config["sources"])
        self.db.persist_observation(self.config["sources"])
        self.assertEqual(self.run_day()["exit_code"], 5)
        self.service.adopt(self.config["destinations"], "remote", 200)
        self.assertEqual(self.baseline(), original)
        self.assertEqual(self.run_day(1)["exit_code"], 5)

    def test_ratio_and_absolute_thresholds_are_independent(self):
        self.adopt()
        self.service.change_guard.policy.update(max_affected_files=100, max_affected_ratio=0.05)
        self.change(2)
        result = self.run_day()
        self.assertEqual(result["exit_code"], 5)
        info = result["change_guard"]["sources"]["source"]
        self.assertEqual(info["affected"], 2)
        self.assertAlmostEqual(info["ratio"], 2 / 30)

    def test_equal_count_threshold_is_allowed_and_small_samples_use_minimum(self):
        self.adopt()
        self.service.change_guard.policy.update(max_affected_files=3, max_affected_ratio=0.0, min_affected_files=4)
        self.change(3)
        result = self.run_day()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["A"]["uploaded"], 3)

    def test_mass_rename_is_detected_as_missing_even_with_many_new_paths(self):
        self.adopt()
        for i in range(4):
            path = self.local / ("file%02d" % i)
            path.rename(path.with_suffix(".locked"))
        result = self.run_day()
        self.assertEqual(result["exit_code"], 5)
        info = result["change_guard"]["sources"]["source"]
        self.assertEqual((info["missing"], info["new"]), (4, 4))
        self.assertEqual(self.transport.calls, [])

    def test_new_files_alone_are_not_mistaken_for_overwritten_files(self):
        self.adopt()
        for i in range(20):
            (self.local / ("new%02d" % i)).write_bytes(b"new")
        result = self.run_day()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["change_guard"]["sources"]["source"]["affected"], 0)
        self.assertIsNone(result["change_guard"]["approval_token"])
        self.assertEqual(result["destinations"]["A"]["uploaded"], 20)

    def test_approval_is_metadata_only_and_preserves_other_destination_pending(self):
        self.adopt()
        self.change(4)
        result = self.run_day()
        before = [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")]
        approved = self.service.approve_changes(result["change_guard"]["approval_token"])
        self.assertEqual(approved["exit_code"], 0)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual([tuple(r) for r in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")], before)
        self.assertEqual(self.run_day()["destinations"]["A"]["uploaded"], 4)
        self.assertEqual(self.service.plan(self.day(1))["destinations"]["B"]["planned"], 4)

    def test_changed_snapshot_or_malformed_token_cannot_clear_pause(self):
        self.adopt()
        self.change(4)
        token = self.run_day()["change_guard"]["approval_token"]
        self.change(1)
        for value in (token, "批准", "0" * 32):
            with self.subTest(token=value), self.assertRaises(ScannerError) as error:
                self.service.approve_changes(value)
            self.assertEqual(error.exception.code, 5)
        self.assertIsNotNone(self.service.change_guard.hold())

    def test_disabling_thresholds_or_raising_them_cannot_clear_existing_pause(self):
        self.adopt()
        self.change(4)
        self.assertEqual(self.run_day()["exit_code"], 5)
        self.service.change_guard.policy.update(enabled=False, max_affected_files=100000, max_affected_ratio=1)
        self.assertEqual(self.run_day(1)["exit_code"], 5)
        self.assertEqual(self.transport.calls, [])

    def test_failed_or_budget_limited_run_does_not_advance_baseline(self):
        self.adopt()
        original = self.baseline()
        self.change(1)
        self.assertEqual(self.run_day(max_transfer="1B")["exit_code"], 8)
        self.assertEqual(self.baseline(), original)
        self.transport.fail_destinations.add("A")
        self.assertEqual(self.run_day()["exit_code"], 1)
        self.assertEqual(self.baseline(), original)

    def test_symlink_replacing_baseline_file_blocks_approval(self):
        self.adopt()
        path = self.local / "file00"
        path.unlink()
        path.symlink_to(self.local / "file01")
        result = self.run_day()
        self.assertEqual(result["exit_code"], 5)
        self.assertIsNone(result["change_guard"]["approval_token"])
        with self.assertRaises(ScannerError):
            self.service.approve_changes("0" * 32)
        self.assertEqual(self.transport.calls, [])

    def test_changed_source_selection_needs_new_explicit_baseline(self):
        self.adopt()
        self.config["sources"][0]["exclude"].append("file00")
        self.db.sync_config(self.config)
        self.assertEqual(self.service.plan(self.day(0))["exit_code"], 5)

    def test_anomaly_in_another_source_also_stops_selected_destination(self):
        self.adopt()
        other = self.base / "other-source"
        other.mkdir()
        for i in range(5):
            (other / str(i)).write_bytes(b"old")
        self.config["sources"].append({"name": "other", "root": str(other), "include": [], "exclude": []})
        self.config["destinations"][2]["maps"].append({"source": "other", "remote_base": "/other"})
        self.db.sync_config(self.config)
        self.service = Service(self.config, self.db, self.transport, self.artifacts())
        plan = self.service.plan(self.day(0))
        self.service.approve_changes(plan["change_guard"]["approval_token"])
        self.change(1)
        for i in range(4):
            (other / str(i)).write_bytes(b"suspicious")
        paused = self.run_day(0)
        self.assertEqual(paused["exit_code"], 5)
        self.assertEqual(paused["change_guard"]["sources"]["other"]["affected"], 4)
        self.assertEqual(self.transport.calls, [])

    def test_corrupt_pause_record_is_fatal_instead_of_disabling_protection(self):
        self.adopt()
        with self.db.conn:
            self.db.conn.execute("INSERT INTO guard_hold VALUES(1,?,'invalid-json')", (time.time(),))
        with self.assertRaises(ScannerError) as error:
            self.run_day()
        self.assertEqual(error.exception.code, 4)
        self.assertEqual(self.transport.calls, [])

    def test_old_schema_readonly_preview_and_atomic_migration_preserve_upload_state(self):
        self.adopt()
        before = [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")]
        with self.db.conn:
            for name in ("guard_file", "guard_baseline", "guard_hold", "retry_file", "retry_destination"):
                self.db.conn.execute("DROP TABLE " + name)
            self.db.conn.execute("PRAGMA user_version=1")
        self.db.close()
        original = Path(self.config["general"]["db"]).read_bytes()
        readonly = Manifest(self.config["general"]["db"], readonly=True)
        try:
            result = Service(self.config, readonly).plan(self.day(0))
            self.assertEqual(result["exit_code"], 5)
            token = result["change_guard"]["approval_token"]
        finally:
            readonly.close()
        self.assertEqual(Path(self.config["general"]["db"]).read_bytes(), original)
        self.db = Manifest(self.config["general"]["db"])
        self.assertEqual(self.db.schema_version, 3)
        self.service = Service(self.config, self.db, self.transport, self.artifacts())
        self.service.approve_changes(token)
        self.assertEqual([tuple(r) for r in self.db.conn.execute("SELECT * FROM upload ORDER BY file_id,dest_id")], before)
        self.assertEqual(self.run_day()["exit_code"], 0)

    def test_new_configuration_options_are_strictly_validated(self):
        mutations = [
            ("rotation", {"enabled": "yes"}), ("rotation", {"start_date": "2026-02-30"}),
            ("rotation", {"utc_offset": "Asia/Shanghai"}), ("rotation", {"utc_offset": "+14:30"}),
            ("rotation", {"destinations": ["A", "B"]}), ("rotation", {"destinations": ["A", "A", "C"]}),
            ("change_guard", {"max_affected_ratio": float("nan")}),
            ("change_guard", {"max_affected_ratio": 1.1}), ("change_guard", {"max_affected_files": True}),
            ("change_guard", {"min_affected_files": 0}), ("change_guard", {"max_affected_fiels": 5}),
        ]
        for block, changes in mutations:
            value = copy.deepcopy(self.raw)
            value[block].update(changes)
            self.config_path.write_text(json.dumps(value))
            with self.subTest(block=block, changes=changes), self.assertRaises(ConfigError):
                load_config(self.config_path)


if __name__ == "__main__":
    unittest.main()
