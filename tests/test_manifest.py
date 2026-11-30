"""Manifest safety properties, independent of rclone or network access."""

import copy
import hashlib
import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import ConfigError, LockBusy, ScannerError
from sync_scanner.runtime import RunLock
from sync_scanner.service import Service


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "source").mkdir()
        (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\n", encoding="utf-8")
        (self.root / "rclone.conf").chmod(0o600)
        config = {
            "general": {"db": "state.db", "log_dir": "logs", "lock": "lock", "rclone_config": "rclone.conf"},
            "sources": [{"name": "source", "root": "source"}],
            "destinations": [{"name": "test", "remote": "webdav", "maps": [
                {"source": "source", "remote_base": "/backup"}
            ]}],
        }
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.config = load_config(self.config_path)
        self.source = self.config["sources"][0]
        self.dest = self.config["destinations"][0]
        self.mapping = self.dest["maps"][0]
        self.path = self.config["general"]["db"]

    def create(self, relative, data=b"original"):
        path = self.root / "source" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def initialize(self):
        database = Manifest(self.path, create=True)
        database.sync_config(self.config)
        return database

    def observe(self, database):
        stats = database.observe([self.source])
        database.persist_observation([self.source])
        return stats

    def approve(self, database):
        source_id, dest_id = database.ids("source", "test")
        sig = fingerprint(self.config, self.source, self.dest, self.mapping)
        with database.conn:
            database.conn.execute("UPDATE source_dest SET parity_at=1,adopted_at=1 WHERE source_id=? AND dest_id=?", (source_id, dest_id))
            for row in database.conn.execute("SELECT * FROM file WHERE source_id=?", (source_id,)).fetchall():
                database.mark_ok(row["id"], dest_id, sig, row["size"], row["mtime_ns"])

    def snapshot(self):
        result = {}
        for path in self.root.rglob("*"):
            if path.is_file():
                metadata = path.stat()
                result[str(path.relative_to(self.root))] = (metadata.st_size, metadata.st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
            elif path.is_dir():
                result[str(path.relative_to(self.root))] = "directory"
        return result

    def table_rows(self, database):
        tables = ("source", "destination", "source_dest", "file", "upload", "remote_only", "run", "run_dest",
                  "batch", "batch_item", "guard_baseline", "guard_file", "guard_hold", "retry_file", "retry_destination")
        return {table: [tuple(row) for row in database.conn.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                for table in tables}

    def legacy_database(self, path=None):
        (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\n")
        metadata = self.create("existing").stat()
        database = Manifest(path or self.path, create=True)
        database.sync_config(self.config)
        source_id, dest_id = database.ids("source", "test")
        # These tests exercise migration safety independently of the scanner's
        # descriptor support. Seed a real file's metadata and old ledger state.
        with database.conn:
            database.conn.execute("UPDATE source SET device=? WHERE id=?", (metadata.st_dev, source_id))
            database.conn.execute("""INSERT INTO file(source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen)
              VALUES(?,?,?,?,?,?,?)""", (source_id, "existing", metadata.st_size, metadata.st_mtime_ns, metadata.st_ino, 123, 123))
            database.conn.execute("CREATE TEMP TABLE observed(source TEXT,rel_path TEXT,size INTEGER,mtime_ns INTEGER,inode INTEGER,PRIMARY KEY(source,rel_path))")
            database.conn.execute("CREATE TEMP TABLE scan_error(source TEXT,prefix TEXT)")
            database.conn.execute("INSERT INTO observed VALUES(?,?,?,?,?)",
                                  (self.source["name"], "existing", metadata.st_size, metadata.st_mtime_ns, metadata.st_ino))
        self.approve(database)
        legacy = fingerprint(self.config, self.source, self.dest, self.mapping, legacy=True)
        row = database.conn.execute("SELECT * FROM file WHERE source_id=?", (source_id,)).fetchone()
        run_id = database.start_run("run")
        with database.conn:
            database.conn.execute("UPDATE source_dest SET fingerprint=?", (legacy,))
            database.conn.execute("UPDATE upload SET fingerprint=?", (legacy,))
            database.conn.execute("INSERT INTO remote_only VALUES(?,?,?,?)", (source_id, dest_id, "remote-only", 4))
            database.conn.execute("INSERT INTO run_dest VALUES(?,?,?,?,?,?)", (run_id, dest_id, 1, 0, 1, 7))
            cursor = database.conn.execute("""INSERT INTO batch(run_id,source_id,dest_id,fingerprint,log_path,started_at)
              VALUES(?,?,?,?,?,?)""", (run_id, source_id, dest_id, legacy, str(self.root / "unfinished.jsonl"), 123))
            database.conn.execute("INSERT INTO batch_item VALUES(?,?,?,?,?,?)",
                                  (cursor.lastrowid, row["id"], row["rel_path"], row["size"], row["mtime_ns"], row["inode"]))
            database.conn.execute("INSERT INTO guard_baseline VALUES(?,?,?)", (source_id, "trusted-source-baseline", 123))
            database.conn.execute("INSERT INTO guard_file VALUES(?,?,?,?)", (source_id, row["rel_path"], row["size"], row["mtime_ns"]))
            database.conn.execute("INSERT INTO guard_hold VALUES(1,?,?)", (123, '{"reasons":["paused before upgrade"]}'))
            database.conn.execute("INSERT INTO retry_file VALUES(?,?,?,?,?,?,?,?,?)",
                                  (row["id"], dest_id, legacy, row["size"], row["mtime_ns"], 2, 456, 1, "HTTP 403"))
            destination_identity = hashlib.sha256(json.dumps([legacy]).encode("utf-8")).hexdigest()
            database.conn.execute("INSERT INTO retry_destination VALUES(?,?,?,?,?,?)",
                                  (dest_id, destination_identity, 2, 456, 1, "HTTP 403"))
        return database

    def test_fingerprint_legacy_and_supplied_endpoints_preserve_the_original_algorithms(self):
        definition = {"type": "webdav", "url": "http://localhost:8080", "user": "account-a"}
        (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\n")
        identity = {"root": self.source["root"], "include": self.source["include"], "exclude": self.source["exclude"],
                    "remote": self.dest["remote"], "remote_base": self.mapping["remote_base"],
                    "rclone_config": self.config["general"]["rclone_config"],
                    "endpoint": {"type": "webdav", "url": "http://localhost:8080", "vendor": None, "root_folder_id": None}}
        expected_legacy = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
        identity["endpoint"]["user"] = "account-a"
        expected_current = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping), expected_current)
        self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping, legacy=True), expected_legacy)
        with mock.patch("builtins.open", side_effect=AssertionError("supplied endpoints must not reread credentials")):
            self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping, endpoints={"webdav": definition}), expected_current)
            self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping, legacy=True, endpoints={"webdav": definition}), expected_legacy)
            identity["endpoint"] = {}
            missing = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
            self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping, endpoints={}), missing)
            identity["endpoint"] = {"type": None, "url": None, "vendor": None, "root_folder_id": None}
            empty = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
            self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping, endpoints={"webdav": {}}), empty)

    def test_legacy_account_migration_is_rejected_before_any_data_change(self):
        database = self.legacy_database()
        try:
            before = self.table_rows(database)
            changes = database.conn.total_changes
            with self.assertRaises(ConfigError) as error:
                database.sync_config(self.config)
            self.assertIn("migrate-endpoint-fingerprint.py", str(error.exception))
            self.assertIn("升级前的 rclone.conf", str(error.exception))
            self.assertEqual(database.conn.total_changes, changes)
            self.assertEqual(self.table_rows(database), before)
        finally:
            database.close()

    def test_legacy_records_do_not_automatically_bind_to_a_different_account(self):
        database = self.legacy_database()
        try:
            before = self.table_rows(database)
            changes = database.conn.total_changes
            (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-b\n")
            with self.assertRaises(ConfigError):
                database.sync_config(self.config)
            self.assertEqual(database.conn.total_changes, changes)
            self.assertEqual(self.table_rows(database), before)
        finally:
            database.close()

    def test_last_legacy_mapping_stops_mixed_config_before_new_rows_are_inserted(self):
        database = self.legacy_database()
        try:
            changed = copy.deepcopy(self.config)
            new_source = dict(self.source, name="new-source", root=str(self.root / "new-source"))
            new_dest = {"name": "new-dest", "remote": "webdav", "maps": [{"source": "new-source", "remote_base": "/new-backup"}]}
            current_dest = {"name": "current-dest", "remote": "webdav", "maps": [{"source": "source", "remote_base": "/current-backup"}]}
            source_id, _ = database.ids("source", "test")
            current = fingerprint(self.config, self.source, current_dest, current_dest["maps"][0])
            with database.conn:
                cursor = database.conn.execute("INSERT INTO destination(name,remote) VALUES(?,?)", (current_dest["name"], current_dest["remote"]))
                database.conn.execute("INSERT INTO source_dest VALUES(?,?,?,?,?,?)",
                                      (source_id, cursor.lastrowid, "/current-backup", current, 123, 123))
            changed["sources"] = [new_source, self.source]
            changed["destinations"] = [new_dest, current_dest, self.dest]
            before = self.table_rows(database)
            changes = database.conn.total_changes
            with self.assertRaises(ConfigError):
                database.sync_config(changed)
            self.assertEqual(database.conn.total_changes, changes)
            self.assertEqual(self.table_rows(database), before)
        finally:
            database.close()

    def test_migrated_account_records_keep_approvals_and_counts(self):
        database = self.legacy_database()
        try:
            current = fingerprint(self.config, self.source, self.dest, self.mapping)
            with database.conn:
                for table in ("source_dest", "upload", "batch", "retry_file"):
                    database.conn.execute("UPDATE " + table + " SET fingerprint=?", (current,))
                destination_identity = hashlib.sha256(json.dumps([current]).encode("utf-8")).hexdigest()
                database.conn.execute("UPDATE retry_destination SET fingerprint=?", (destination_identity,))
            before = self.table_rows(database)
            database.sync_config(self.config)
            self.assertEqual(self.table_rows(database), before)
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
            self.assertEqual(list(database.candidates(self.source, self.dest, current)), [])
        finally:
            database.close()

    def partial_old_uploads_require_migration(self, approved):
        database = self.legacy_database()
        try:
            current = fingerprint(self.config, self.source, self.dest, self.mapping)
            with database.conn:
                database.conn.execute("UPDATE source_dest SET fingerprint=?,parity_at=?,adopted_at=?",
                                      (current, 123 if approved else None, 123 if approved else None))
            self.assertEqual(database.gate(self.config, self.source, self.dest, self.mapping), approved)
            before = self.table_rows(database)
            changes = database.conn.total_changes
            with self.assertRaises(ConfigError) as error:
                database.sync_config(self.config)
            self.assertIn("migrate-endpoint-fingerprint.py", str(error.exception))
            self.assertEqual(database.conn.total_changes, changes)
            self.assertEqual(self.table_rows(database), before)
        finally:
            database.close()

    def test_partial_old_uploads_with_current_approval_are_rejected_before_dml(self):
        self.partial_old_uploads_require_migration(approved=True)

    def test_unconfigured_historical_source_does_not_block_current_mapping(self):
        database = self.legacy_database()
        try:
            current = fingerprint(self.config, self.source, self.dest, self.mapping)
            old_sid, did = database.ids("source", "test")
            old_upload = tuple(database.conn.execute("SELECT * FROM upload").fetchone())
            with database.conn:
                database.conn.execute("UPDATE source SET name='archived-source' WHERE id=?", (old_sid,))
                cursor = database.conn.execute("INSERT INTO source(name,local_root) VALUES(?,?)",
                                               (self.source["name"], self.source["root"]))
                database.conn.execute("INSERT INTO source_dest VALUES(?,?,?,?,?,?)",
                                      (cursor.lastrowid, did, self.mapping["remote_base"], current, 123, 123))
            database.sync_config(self.config)
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
            self.assertEqual(tuple(database.conn.execute("SELECT * FROM upload").fetchone()), old_upload)
        finally:
            database.close()

    def test_partial_old_uploads_with_cleared_approval_are_rejected_before_dml(self):
        self.partial_old_uploads_require_migration(approved=False)

    def test_old_batch_and_retry_history_alone_do_not_block_a_current_mapping(self):
        database = self.legacy_database()
        try:
            current = fingerprint(self.config, self.source, self.dest, self.mapping)
            with database.conn:
                database.conn.execute("UPDATE source_dest SET fingerprint=?", (current,))
                database.conn.execute("UPDATE upload SET fingerprint=?", (current,))
            before = self.table_rows(database)
            database.sync_config(self.config)
            self.assertEqual(self.table_rows(database), before)
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
        finally:
            database.close()

    def test_anonymous_legacy_identity_remains_compatible(self):
        metadata = self.create("existing").stat()
        database = self.initialize()
        try:
            sid, _ = database.ids(self.source["name"], self.dest["name"])
            with database.conn:
                database.conn.execute("""INSERT INTO file(source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen)
                  VALUES(?,?,?,?,?,?,?)""", (sid, "existing", metadata.st_size, metadata.st_mtime_ns,
                                           metadata.st_ino, 123, 123))
            self.approve(database)
            self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping),
                             fingerprint(self.config, self.source, self.dest, self.mapping, legacy=True))
            before = self.table_rows(database)
            database.sync_config(self.config)
            self.assertEqual(self.table_rows(database), before)
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
        finally:
            database.close()

    def test_real_config_changes_still_invalidate_legacy_approvals(self):
        for index, change in enumerate(("url", "root", "remote_base", "remote", "include", "exclude")):
            with self.subTest(change=change):
                database = self.legacy_database(self.root / ("case-%d.db" % index))
                try:
                    changed = copy.deepcopy(self.config)
                    source, dest = changed["sources"][0], changed["destinations"][0]
                    mapping = dest["maps"][0]
                    if change == "url":
                        (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:9090\nuser = account-a\n")
                    elif change == "root":
                        source["root"] = str(self.root / "relocated-source")
                    elif change == "remote_base":
                        mapping["remote_base"] = "/relocated-backup"
                    elif change == "remote":
                        dest["remote"] = "another-remote"
                        (self.root / "rclone.conf").write_text("[another-remote]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\n")
                    elif change == "include":
                        source["include"] = ["*.jpg"]
                    else:
                        source["exclude"] = list(source["exclude"]) + ["ignored"]
                    database.sync_config(changed)
                    self.assertFalse(database.gate(changed, source, dest, mapping))
                    row = database.conn.execute("SELECT * FROM source_dest").fetchone()
                    self.assertEqual(row["fingerprint"], fingerprint(changed, source, dest, mapping))
                    self.assertIsNone(row["parity_at"])
                    self.assertIsNone(row["adopted_at"])
                finally:
                    database.close()

    def test_explicit_remote_rebind_invalidates_instead_of_reusing_legacy_success(self):
        database = self.legacy_database()
        try:
            old_uploads = [tuple(row) for row in database.conn.execute("SELECT * FROM upload")]
            ids = database.ids("source", "test")
            (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-b\n")
            database.sync_config(self.config, allow_legacy_rebind=True)
            self.assertEqual(database.ids("source", "test"), ids)
            self.assertEqual([tuple(row) for row in database.conn.execute("SELECT * FROM upload")], old_uploads)
            self.assertFalse(database.gate(self.config, self.source, self.dest, self.mapping))
            current = fingerprint(self.config, self.source, self.dest, self.mapping)
            self.assertEqual(len(list(database.candidates(self.source, self.dest, current))), 1)
            row = database.conn.execute("SELECT * FROM source_dest").fetchone()
            self.assertIsNone(row["parity_at"])
            self.assertIsNone(row["adopted_at"])
        finally:
            database.close()

    def test_readonly_plan_has_no_filesystem_or_manifest_changes(self):
        self.create("existing")
        database = self.initialize()
        self.observe(database)
        self.approve(database)
        database.close()
        self.create("new")
        before = self.snapshot()
        database = Manifest(self.path, readonly=True)
        try:
            result = Service(self.config, database).plan([self.dest], limit=5)
            self.assertEqual(result["destinations"]["test"]["planned"], 1)
            self.assertEqual(result["destinations"]["test"]["files"][0]["path"], "new")
        finally:
            database.close()
        self.assertEqual(self.snapshot(), before)

    def test_corrupt_database_is_not_rebuilt(self):
        original = b"corrupt database content\x00keep this evidence"
        Path(self.path).write_bytes(original)
        with self.assertRaises((ScannerError, sqlite3.DatabaseError)):
            Manifest(self.path, create=True)
        self.assertEqual(Path(self.path).read_bytes(), original)

    def test_missing_database_readonly_does_not_create_it(self):
        with self.assertRaises(ScannerError):
            Manifest(self.path, readonly=True)
        self.assertFalse(Path(self.path).exists())

    def test_same_manifest_is_exclusive_even_with_different_lock_files(self):
        first_lock = RunLock(self.root / "lock-one")
        second_lock = RunLock(self.root / "lock-two")
        with first_lock, second_lock:
            database = self.initialize()
            try:
                with self.assertRaises(LockBusy):
                    Manifest(self.path)
                with self.assertRaises(LockBusy):
                    Manifest(self.path, readonly=True)
            finally:
                database.close()

    def test_unreadable_subtree_does_not_become_missing(self):
        self.create("blocked/keep")
        removed = self.create("removed")
        self.create("visible")
        database = self.initialize()
        try:
            self.observe(database)
            self.approve(database)
            removed.unlink()
            from sync_scanner import scanner
            original = scanner._open_relative_directory

            def deny(root_fd, relative):
                if relative == "blocked":
                    raise PermissionError("test failure")
                return original(root_fd, relative)

            with mock.patch.object(scanner, "_open_relative_directory", side_effect=deny):
                stats = self.observe(database)
            self.assertEqual(stats["source"]["errors"], 1)
            rows = {row["rel_path"]: row for row in database.conn.execute("SELECT f.rel_path,f.present,u.status FROM file f JOIN upload u ON u.file_id=f.id")}
            self.assertEqual((rows["blocked/keep"]["present"], rows["blocked/keep"]["status"]), (1, "ok"))
            self.assertEqual((rows["removed"]["present"], rows["removed"]["status"]), (0, "missing"))
        finally:
            database.close()

    def test_missing_root_cannot_clear_existing_file_state(self):
        file = self.create("existing")
        database = self.initialize()
        try:
            self.observe(database)
            file.unlink()
            (self.root / "source").rmdir()
            with self.assertRaises(ScannerError):
                database.observe([self.source])
            self.assertEqual(database.conn.execute("SELECT present FROM file").fetchone()[0], 1)
        finally:
            database.close()

    def test_source_mapping_or_endpoint_change_invalidates_gate(self):
        database = self.initialize()
        try:
            self.approve(database)
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
            changed_mapping = dict(self.mapping, remote_base="/different")
            self.assertFalse(database.gate(self.config, self.source, self.dest, changed_mapping))
            changed_source = dict(self.source, root=str(self.root / "other"))
            self.assertFalse(database.gate(self.config, changed_source, self.dest, self.mapping))
            (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:9090\n", encoding="utf-8")
            self.assertFalse(database.gate(self.config, self.source, self.dest, self.mapping))
        finally:
            database.close()

    def test_account_change_invalidates_gate_and_each_old_success(self):
        conf = self.root / "rclone.conf"
        conf.write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\npass = first-value\n")
        self.create("existing")
        database = self.initialize()
        try:
            self.observe(database)
            self.approve(database)
            self.assertEqual(Service(self.config, database).plan([self.dest])["destinations"]["test"]["planned"], 0)
            conf.write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-b\npass = first-value\n")
            report = Service(self.config, database).plan([self.dest])["destinations"]["test"]
            self.assertEqual(report["planned"], 1)
            self.assertTrue(report["blocked"])
            self.assertFalse(database.gate(self.config, self.source, self.dest, self.mapping))
            database.sync_config(self.config)
            self.assertFalse(database.gate(self.config, self.source, self.dest, self.mapping))
        finally:
            database.close()

    def test_password_rotation_keeps_account_success_and_approvals(self):
        conf = self.root / "rclone.conf"
        conf.write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\npass = first-value\n")
        self.create("existing")
        database = self.initialize()
        try:
            self.observe(database)
            self.approve(database)
            conf.write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser = account-a\npass = rotated-value\n")
            report = Service(self.config, database).plan([self.dest])["destinations"]["test"]
            self.assertEqual(report["planned"], 0)
            self.assertFalse(report["blocked"])
            self.assertTrue(database.gate(self.config, self.source, self.dest, self.mapping))
        finally:
            database.close()

    def test_empty_account_keeps_previous_anonymous_identity(self):
        previous = fingerprint(self.config, self.source, self.dest, self.mapping)
        (self.root / "rclone.conf").write_text("[webdav]\ntype = webdav\nurl = http://localhost:8080\nuser =\n")
        self.assertEqual(fingerprint(self.config, self.source, self.dest, self.mapping), previous)

    def test_candidates_blacklist_filters_exact_paths_before_pagination(self):
        self.create("a", b"a")
        self.create("b", b"bb")
        database = self.initialize()
        try:
            self.observe(database)
            sig = fingerprint(self.config, self.source, self.dest, self.mapping)
            self.assertEqual([row["rel_path"] for row in database.candidates(
                self.source, self.dest, sig, blacklist=["a"])], ["b"])
            self.assertEqual([row["rel_path"] for row in database.candidates(
                self.source, self.dest, sig, limit=1, order="size_desc", blacklist=["a"])], ["b"])
            self.assertEqual(list(database.candidates(
                self.source, self.dest, sig, blacklist=["a", "b"])), [])
        finally:
            database.close()

    def test_candidates_can_order_by_size_desc_with_stable_pagination(self):
        for name, size in (("small", 10), ("large-b", 300), ("medium", 30), ("large-a", 300), ("large-c", 20)):
            self.create(name, b"x" * size)
        database = self.initialize()
        try:
            self.observe(database)
            sig = fingerprint(self.config, self.source, self.dest, self.mapping)
            first = list(database.candidates(self.source, self.dest, sig, limit=2, order="size_desc"))
            self.assertEqual([row["rel_path"] for row in first], ["large-a", "large-b"])
            second = list(database.candidates(self.source, self.dest, sig, (first[-1]["size"], first[-1]["rel_path"]),
                                              limit=2, order="size_desc"))
            self.assertEqual([row["rel_path"] for row in second], ["medium", "large-c"])
            third = list(database.candidates(self.source, self.dest, sig, (second[-1]["size"], second[-1]["rel_path"]),
                                             limit=2, order="size_desc"))
            self.assertEqual([row["rel_path"] for row in third], ["small"])
            with self.assertRaises(ScannerError):
                list(database.candidates(self.source, self.dest, sig, "bad-cursor", order="size_desc"))
        finally:
            database.close()

    def test_same_size_modification_and_old_mtime_new_file_are_candidates(self):
        original = self.create("existing", b"1234")
        database = self.initialize()
        try:
            self.observe(database)
            self.approve(database)
            before = original.stat().st_mtime_ns
            original.write_bytes(b"abcd")
            os.utime(original, ns=(before + 1000000000, before + 1000000000))
            old = self.create("old-new", b"x")
            os.utime(old, ns=(1, 1))
            database.observe([self.source])
            sig = fingerprint(self.config, self.source, self.dest, self.mapping)
            rows = list(database.candidates(self.source, self.dest, sig))
            self.assertEqual({row["rel_path"] for row in rows}, {"existing", "old-new"})
            self.assertEqual({row["rel_path"]: row["reason"] for row in rows}, {"existing": "changed", "old-new": "new"})
        finally:
            database.close()

    def test_deleted_then_identical_file_reappearance_is_not_uploaded(self):
        original = self.create("existing", b"1234")
        metadata = original.stat()
        database = self.initialize()
        try:
            self.observe(database)
            self.approve(database)
            original.unlink()
            self.observe(database)
            self.assertEqual(database.conn.execute("SELECT status FROM upload").fetchone()[0], "missing")
            original.write_bytes(b"1234")
            os.utime(original, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            self.observe(database)
            sig = fingerprint(self.config, self.source, self.dest, self.mapping)
            self.assertEqual(list(database.candidates(self.source, self.dest, sig)), [])
            self.assertEqual(database.conn.execute("SELECT status FROM upload").fetchone()[0], "ok")
        finally:
            database.close()

    def test_readonly_rejects_crash_wal_without_mutating_it(self):
        database = self.initialize()
        database.close()
        crash_writer = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=WAL')
connection.execute("INSERT INTO run(command,started_at,status) VALUES('scan',1,'running')")
connection.commit()
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", crash_writer, self.path], check=True, timeout=10)
        self.assertGreater(Path(self.path + "-wal").stat().st_size, 0)
        before = self.snapshot()
        with self.assertRaisesRegex(ScannerError, "WAL"):
            Manifest(self.path, readonly=True)
        self.assertEqual(self.snapshot(), before)
        database = Manifest(self.path)
        try:
            self.assertEqual(database.conn.execute("SELECT count(*) FROM run").fetchone()[0], 1)
        finally:
            database.close()
        database = Manifest(self.path, readonly=True)
        database.close()

    def start_lock_worker(self, with_uploader=False):
        worker_code = """
import json, signal, subprocess, sys
from sync_scanner.db import Manifest
from sync_scanner.runtime import RunLock
lock = RunLock(sys.argv[2])
lock.__enter__()
database = Manifest(sys.argv[1])
uploader = None
if sys.argv[3] == 'yes':
    uploader = subprocess.Popen(
        [sys.executable, '-c', 'import signal; signal.pause()'],
        pass_fds=(lock.fd, database.fd), start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps({'pid': uploader.pid if uploader else None}), flush=True)
signal.pause()
"""
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        worker = subprocess.Popen(
            [sys.executable, "-c", worker_code, self.path, str(self.root / "process.lock"), "yes" if with_uploader else "no"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
        )
        ready, _, _ = select.select([worker.stdout], [], [], 10)
        if not ready:
            worker.kill()
            worker.communicate(timeout=5)
            self.fail("lock worker did not become ready")
        line = worker.stdout.readline()
        if not line:
            _, error = worker.communicate(timeout=5)
            self.fail("lock worker failed: " + error)
        return worker, json.loads(line)["pid"]

    def test_sigkill_releases_process_lock_and_allows_stale_metadata_recovery(self):
        database = self.initialize()
        database.close()
        worker, _ = self.start_lock_worker()
        try:
            with self.assertRaises(LockBusy):
                Manifest(self.path)
            with self.assertRaises(LockBusy):
                with RunLock(self.root / "process.lock"):
                    self.fail("active lock was acquired")
        finally:
            worker.kill()
            worker.communicate(timeout=5)
        with RunLock(self.root / "process.lock") as lock:
            self.assertTrue(lock.recovered)
            database = Manifest(self.path)
            database.close()

    def test_orphan_uploader_keeps_inherited_locks_until_it_exits(self):
        database = self.initialize()
        database.close()
        worker, uploader_pid = self.start_lock_worker(with_uploader=True)
        try:
            worker.kill()
            worker.communicate(timeout=5)
            with self.assertRaises(LockBusy):
                Manifest(self.path)
            with self.assertRaises(LockBusy):
                with RunLock(self.root / "process.lock"):
                    self.fail("orphan uploader's lock was acquired")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.communicate(timeout=5)
            if uploader_pid is not None:
                try:
                    os.killpg(uploader_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 5
        while True:
            try:
                database = Manifest(self.path)
                database.close()
                break
            except LockBusy:
                if time.monotonic() >= deadline:
                    self.fail("uploader did not release inherited manifest lock")
                time.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
