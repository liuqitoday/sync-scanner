"""Account-aware upgrades preserve proven uploads without scanning or copying."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import quote

from sync_scanner import endpoint_migration as migration
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import ScannerError
from sync_scanner.runtime import RunLock


TABLES = ("source", "destination", "source_dest", "file", "upload", "remote_only",
          "run", "run_dest", "batch", "batch_item", "guard_baseline", "guard_file",
          "guard_hold", "retry_file", "retry_destination")
MIGRATED_TABLES = {"source_dest", "upload", "batch", "retry_file", "retry_destination"}


class EndpointMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="endpoint-migration-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "config.json"
        self.credentials = self.root / "rclone.conf"
        self.previous_credentials = self.root / "rclone-before-upgrade.conf"
        self.endpoint = {"type": "webdav", "url": "http://127.0.0.1:1/dav", "vendor": "other",
                         "root_folder_id": "unchanged-root", "user": "same-account",
                         "pass": "not-a-real-credential"}
        self.write_credentials(self.credentials, self.endpoint)
        self.write_credentials(self.previous_credentials, self.endpoint)
        for name in ("photos", "docs"):
            (self.root / name).mkdir()
            (self.root / name / "untouched.txt").write_bytes(b"source stays unchanged")
        raw = {"general": {"db": str(self.root / "manifest.db"), "lock": str(self.root / "run.lock"),
                            "log_dir": str(self.root / "logs"), "rclone": sys.executable,
                            "rclone_config": str(self.credentials)},
               "sources": [{"name": name, "root": str(self.root / name)} for name in ("photos", "docs")],
               "destinations": [{"name": "cloud_" + name, "remote": "openlist", "maps": [
                   {"source": source, "remote_base": "/%s/%s" % (name, source)}
                   for source in ("photos", "docs")]} for name in ("a", "b", "c")],
               "change_guard": {"enabled": True}, "retry": {"enabled": True}}
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.config = load_config(self.config_path)
        self.path = Path(self.config["general"]["db"])
        self.signatures = {}
        self.destination_signatures = {}
        database = Manifest(self.path, create=True)
        try:
            database.sync_config(self.config)
            with database.conn:
                database.conn.execute("INSERT INTO run(id,command,started_at,finished_at,status,uploaded_count,uploaded_bytes,summary) VALUES(1,'run',10,20,'failed',3,30,'original summary')")
                file_id = 0
                for source in self.config["sources"]:
                    sid, _ = database.ids(source["name"], "cloud_a")
                    database.conn.execute("INSERT INTO guard_baseline VALUES(?,?,?)", (sid, "guard-" + source["name"], 50.0))
                    for index in (0, 1):
                        file_id += 1
                        relative = "known.txt" if index == 0 else "pending.txt"
                        size, mtime, inode = 10 + file_id, 1000000000 + file_id, 100 + file_id
                        database.conn.execute("INSERT INTO file(id,source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,1,2,?)",
                                              (file_id, sid, relative, size, mtime, inode, int(file_id != 2)))
                        database.conn.execute("INSERT INTO guard_file VALUES(?,?,?,?)", (sid, relative, size, mtime))
                database.conn.execute("INSERT INTO guard_hold VALUES(1,60,?)", (json.dumps({"reason": "manual pause remains"}),))
                batch_id = 0
                for destination in self.config["destinations"]:
                    old_values, new_values = [], []
                    for mapping in destination["maps"]:
                        source = next(source for source in self.config["sources"] if source["name"] == mapping["source"])
                        sid, did = database.ids(source["name"], destination["name"])
                        old = fingerprint(self.config, source, destination, mapping, legacy=True)
                        new = fingerprint(self.config, source, destination, mapping)
                        self.assertNotEqual(old, new)
                        self.signatures[(sid, did)] = (old, new)
                        old_values.append(old)
                        new_values.append(new)
                        database.conn.execute("UPDATE source_dest SET fingerprint=?,parity_at=?,adopted_at=? WHERE source_id=? AND dest_id=?",
                                              (old, 70.0 + sid, 80.0 + sid, sid, did))
                        files = database.conn.execute("SELECT * FROM file WHERE source_id=? ORDER BY id", (sid,)).fetchall()
                        for item in files:
                            status = {1: "ok", 2: "missing", 3: "error", 4: "pending"}[item["id"]]
                            uploaded = 100.0 if status == "ok" else None
                            database.conn.execute("INSERT INTO upload VALUES(?,?,?,?,?,?,?,?,?)",
                                                  (item["id"], did, old, item["size"], item["mtime_ns"], uploaded,
                                                   status, 4, "retained diagnostic"))
                            if item["id"] >= 3:
                                database.conn.execute("INSERT INTO retry_file VALUES(?,?,?,?,?,?,?,?,?)",
                                                      (item["id"], did, old, item["size"], item["mtime_ns"],
                                                       3, 2000000000.0, 1, "HTTP 403"))
                        batch_id += 1
                        database.conn.execute("INSERT INTO batch VALUES(?,?,?,?,?,?,?,?)",
                                              (batch_id, 1, sid, did, old, str(self.root / "old-logs" / (str(batch_id) + ".jsonl")),
                                               "finished" if sid == 1 else "running", 90.0 + batch_id))
                        item = files[0]
                        database.conn.execute("INSERT INTO batch_item VALUES(?,?,?,?,?,?)",
                                              (batch_id, item["id"], item["rel_path"], item["size"], item["mtime_ns"], item["inode"]))
                        database.conn.execute("INSERT INTO remote_only VALUES(?,?,?,?)", (sid, did, "remote-retained.txt", 9))
                    old_destination = self.destination_identity(old_values)
                    new_destination = self.destination_identity(new_values)
                    self.destination_signatures[did] = (old_destination, new_destination)
                    database.conn.execute("INSERT INTO retry_destination VALUES(?,?,?,?,?,?)",
                                          (did, old_destination, 5, 2000000010.0, 1, "HTTP 429"))
                    database.conn.execute("INSERT INTO run_dest VALUES(1,?,7,3,4,30)", (did,))
        finally:
            database.close()

    @staticmethod
    def destination_identity(signatures):
        return hashlib.sha256(json.dumps(sorted(signatures)).encode("utf-8")).hexdigest()

    @staticmethod
    def write_credentials(path, endpoint):
        path.write_text("[openlist]\n" + "".join("%s = %s\n" % item for item in endpoint.items()), encoding="utf-8")
        path.chmod(0o600)

    def file_snapshot(self, ledger_only=False):
        if ledger_only:
            paths = [Path(str(self.path) + suffix) for suffix in ("", ".guard", "-wal", "-shm", "-journal")]
        else:
            paths = list(self.root.rglob("*"))
        result = {}
        for path in paths:
            if path.is_symlink():
                result[str(path.relative_to(self.root))] = ("symlink", os.readlink(str(path)))
            elif path.is_file():
                result[str(path.relative_to(self.root))] = (path.read_bytes(), path.stat().st_mtime_ns)
            elif path.is_dir():
                result[str(path.relative_to(self.root))] = "directory"
        return result

    def rows(self, path=None, connection=None):
        owned = connection is None
        if owned:
            selected = self.path if path is None else Path(path)
            connection = sqlite3.connect("file:" + quote(str(selected), safe="/") + "?mode=ro&immutable=1", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            return {table: [dict(row) for row in connection.execute("SELECT * FROM %s ORDER BY rowid" % table)] for table in TABLES}
        finally:
            if owned:
                connection.close()

    def edit(self, statement, parameters=()):
        connection = sqlite3.connect(str(self.path))
        try:
            connection.execute(statement, parameters)
            connection.commit()
        finally:
            connection.close()

    def backups(self):
        return {path for path in self.root.rglob("*") if path.is_file() and not path.is_symlink()
                and path != self.path and path.read_bytes().startswith(b"SQLite format 3\x00")}

    @staticmethod
    def without_migrated_fingerprints(rows):
        return {table: [{key: value for key, value in row.items()
                         if not (table in MIGRATED_TABLES and key == "fingerprint")} for row in items]
                for table, items in rows.items()}

    def assert_new_fingerprints(self, rows):
        files = {row["id"]: row["source_id"] for row in rows["file"]}
        for table in ("source_dest", "batch"):
            for row in rows[table]:
                self.assertEqual(row["fingerprint"], self.signatures[(row["source_id"], row["dest_id"])][1])
        for table in ("upload", "retry_file"):
            for row in rows[table]:
                self.assertEqual(row["fingerprint"], self.signatures[(files[row["file_id"]], row["dest_id"])][1])
        for row in rows["retry_destination"]:
            self.assertEqual(row["fingerprint"], self.destination_signatures[row["dest_id"]][1])

    def apply(self, **kwargs):
        return migration.migrate(self.config_path, apply=True,
                                 previous_rclone_config=self.previous_credentials, **kwargs)

    def test_default_dry_run_changes_no_files_or_metadata(self):
        before = self.file_snapshot()
        result = migration.migrate(self.config_path)
        self.assertIsInstance(result, dict)
        self.assertEqual(self.file_snapshot(), before)
        self.assertFalse(self.backups())

    def test_missing_manifest_is_not_created(self):
        missing = self.root / "absent.db"
        before = self.file_snapshot()
        with self.assertRaises(ScannerError):
            migration.migrate(self.config_path, db_path=missing)
        self.assertEqual(self.file_snapshot(), before)
        self.assertFalse(missing.exists())

    def test_apply_requires_pre_upgrade_account_evidence(self):
        before = self.rows()
        with self.assertRaises(ScannerError):
            migration.migrate(self.config_path, apply=True)
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.backups())

    def test_changing_account_cannot_promote_legacy_uploads(self):
        changed = dict(self.endpoint, user="different-account")
        self.write_credentials(self.credentials, changed)
        before = self.rows()
        with self.assertRaises(ScannerError):
            self.apply()
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.backups())

    def test_pre_upgrade_endpoint_fields_must_match(self):
        before = self.rows()
        for key, changed in (("type", "local"), ("url", "http://127.0.0.1:2/dav"),
                             ("vendor", "nextcloud"), ("root_folder_id", "different-root")):
            with self.subTest(key=key):
                self.write_credentials(self.previous_credentials, dict(self.endpoint, **{key: changed}))
                with self.assertRaises(ScannerError):
                    self.apply()
                self.assertEqual(self.rows(), before)
                self.assertFalse(self.backups())

    def test_password_rotation_does_not_invalidate_same_account_evidence(self):
        self.write_credentials(self.credentials, dict(self.endpoint, **{"pass": "rotated-test-credential"}))
        self.apply()
        self.assert_new_fingerprints(self.rows())

    def test_only_endpoint_fingerprints_change_and_all_other_rows_survive(self):
        before = self.rows()
        self.apply()
        after = self.rows()
        self.assert_new_fingerprints(after)
        self.assertEqual(self.without_migrated_fingerprints(after), self.without_migrated_fingerprints(before))
        self.assertEqual(after["guard_baseline"], before["guard_baseline"])
        self.assertEqual(after["guard_hold"], before["guard_hold"])

    def test_partly_upgraded_mapping_keeps_approvals_and_repairs_old_evidence(self):
        old, new = self.signatures[(1, 1)]
        self.edit("UPDATE source_dest SET fingerprint=? WHERE source_id=1 AND dest_id=1", (new,))
        self.edit("UPDATE upload SET fingerprint=? WHERE file_id=2 AND dest_id=1", (new,))
        before = self.rows()
        self.assertEqual(next(row for row in before["upload"] if row["file_id"] == 1 and row["dest_id"] == 1)["fingerprint"], old)
        self.apply()
        after = self.rows()
        self.assert_new_fingerprints(after)
        self.assertEqual(self.without_migrated_fingerprints(after), self.without_migrated_fingerprints(before))

    def test_cleared_new_mapping_gate_cannot_be_reconstructed_from_uploads(self):
        self.edit("UPDATE source_dest SET fingerprint=?,parity_at=NULL,adopted_at=NULL WHERE source_id=1 AND dest_id=1",
                  (self.signatures[(1, 1)][1],))
        before = self.rows()
        with self.assertRaises(ScannerError):
            self.apply()
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.backups())

    def test_reapply_is_noop_without_previous_credentials_or_another_backup(self):
        self.apply()
        before = self.rows()
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.previous_credentials.unlink()
        result = migration.migrate(self.config_path, apply=True)
        self.assertIsInstance(result, dict)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.backups(), backups)

    def test_backup_is_private_and_contains_complete_pre_migration_state(self):
        before = self.rows()
        previous_umask = os.umask(0o022)
        try:
            self.apply()
        finally:
            os.umask(previous_umask)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        backup = next(iter(backups))
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.rows(backup), before)

    def test_two_applications_in_same_timestamp_preserve_both_backups(self):
        before = self.rows()
        with mock.patch("time.strftime", return_value="20261124-000000"):
            self.apply()
            first = self.backups()
            self.assertEqual(len(first), 1)
            old, _ = self.signatures[(1, 1)]
            self.edit("UPDATE upload SET fingerprint=? WHERE file_id=1 AND dest_id=1", (old,))
            partial = self.rows()
            self.apply()
        backups = self.backups()
        self.assertEqual(len(backups), 2)
        self.assertEqual(self.rows(next(iter(first))), before)
        self.assertEqual(self.rows(next(iter(backups - first))), partial)

    def test_sql_failure_rolls_back_all_changes_and_keeps_valid_backup(self):
        before = self.rows()

        def partial_failure(connection, rows):
            connection.execute("UPDATE upload SET last_error='partial write must roll back' WHERE file_id=1 AND dest_id=1")
            connection.execute("UPDATE source_dest SET fingerprint='partial-write'")
            raise ScannerError("injected migration failure")

        with mock.patch.object(migration, "apply_rewrites", side_effect=partial_failure):
            with self.assertRaises(ScannerError):
                self.apply()
        self.assertEqual(self.rows(), before)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.rows(next(iter(backups))), before)

    def test_rollback_failure_still_closes_writer_and_releases_all_locks(self):
        before = self.rows()
        connect = sqlite3.connect
        writers = []

        class RollbackFailure:
            def __init__(self, connection):
                self.connection = connection
                self.closed = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def __setattr__(self, name, value):
                if name in ("connection", "closed"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(self.connection, name, value)

            def rollback(self):
                raise sqlite3.OperationalError("injected rollback failure")

            def close(self):
                self.closed = True
                self.connection.close()

        def retained_writer(*args, **kwargs):
            connection = connect(*args, **kwargs)
            if args and isinstance(args[0], str) and "mode=rw" in args[0]:
                wrapper = RollbackFailure(connection)
                writers.append(wrapper)
                return wrapper
            return connection

        try:
            with mock.patch.object(migration.sqlite3, "connect", side_effect=retained_writer), \
                    mock.patch.object(migration, "_backup", side_effect=OSError("injected backup failure")):
                with self.assertRaises(ScannerError) as caught:
                    self.apply()
            self.assertEqual(caught.exception.code, 4)
            self.assertEqual(len(writers), 1)
            self.assertTrue(writers[0].closed)
            with self.assertRaises(sqlite3.ProgrammingError):
                writers[0].connection.execute("SELECT 1")
            self.assertEqual(self.rows(), before)
            with RunLock(self.config["general"]["lock"]):
                database = Manifest(self.path)
                try:
                    database.conn.execute("BEGIN IMMEDIATE")
                    database.conn.rollback()
                finally:
                    database.close()
        finally:
            # A regression must not keep a test SQLite writer alive afterward.
            for writer in writers:
                writer.connection.close()

    def test_silent_changes_to_upload_status_or_guard_identity_are_rolled_back(self):
        original = migration.apply_rewrites
        statements = ("UPDATE upload SET status='error' WHERE file_id=1 AND dest_id=1",
                      "UPDATE guard_baseline SET fingerprint='silently-altered-guard' WHERE source_id=1")
        for statement in statements:
            with self.subTest(statement=statement):
                before = self.rows()
                existing_backups = self.backups()

                def alter_unrelated_state(connection, rows):
                    changed = original(connection, rows)
                    connection.execute(statement)
                    return changed

                with mock.patch.object(migration, "apply_rewrites", side_effect=alter_unrelated_state):
                    with self.assertRaises(ScannerError):
                        self.apply()
                self.assertEqual(self.rows(), before)
                created = self.backups() - existing_backups
                self.assertEqual(len(created), 1)
                self.assertEqual(self.rows(next(iter(created))), before)

    def test_credential_edit_during_rewrites_rejects_commit_and_keeps_backup(self):
        before = self.rows()
        original = migration.apply_rewrites

        def edit_credentials(connection, rows):
            changed = original(connection, rows)
            # The account identity still matches, but the checked input file
            # changed after planning. Do not commit using that stale check.
            self.write_credentials(self.credentials, dict(self.endpoint, **{"pass": "changed-during-migration"}))
            return changed

        with mock.patch.object(migration, "apply_rewrites", side_effect=edit_credentials):
            with self.assertRaises(ScannerError) as caught:
                self.apply()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.rows(), before)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.rows(next(iter(backups))), before)

    def test_unknown_mapping_upload_or_destination_identity_is_rejected(self):
        cases = (("source_dest", "source_id=1 AND dest_id=1"),
                 ("upload", "file_id=1 AND dest_id=1"), ("retry_destination", "dest_id=1"))
        for table, condition in cases:
            with self.subTest(table=table):
                if table == "retry_destination":
                    old = self.destination_signatures[1][0]
                else:
                    old = self.signatures[(1, 1)][0]
                self.edit("UPDATE %s SET fingerprint='unrecognized-identity' WHERE %s" % (table, condition))
                before = self.rows()
                with self.assertRaises(ScannerError):
                    self.apply()
                self.assertEqual(self.rows(), before)
                self.assertFalse(self.backups())
                self.edit("UPDATE %s SET fingerprint=? WHERE %s" % (table, condition), (old,))

    def test_unknown_historical_batch_and_retry_file_are_retained_unchanged(self):
        self.edit("UPDATE batch SET fingerprint='historical-batch' WHERE id=1")
        self.edit("UPDATE retry_file SET fingerprint='historical-retry',mtime_ns=1 WHERE file_id=3 AND dest_id=1")
        before = self.rows()
        self.apply()
        after = self.rows()
        self.assertEqual(next(row for row in after["batch"] if row["id"] == 1),
                         next(row for row in before["batch"] if row["id"] == 1))
        self.assertEqual(next(row for row in after["retry_file"] if row["file_id"] == 3 and row["dest_id"] == 1),
                         next(row for row in before["retry_file"] if row["file_id"] == 3 and row["dest_id"] == 1))
        for row in after["upload"]:
            source = next(item["source_id"] for item in after["file"] if item["id"] == row["file_id"])
            self.assertEqual(row["fingerprint"], self.signatures[(source, row["dest_id"])][1])

    def test_active_run_lock_blocks_both_dry_and_apply_without_database_writes(self):
        with RunLock(self.config["general"]["lock"]):
            before = self.file_snapshot(ledger_only=True)
            for apply in (False, True):
                with self.subTest(apply=apply), self.assertRaises(ScannerError) as caught:
                    migration.migrate(self.config_path, apply=apply, previous_rclone_config=self.previous_credentials)
                self.assertEqual(caught.exception.code, 3)
                self.assertEqual(self.file_snapshot(ledger_only=True), before)

    def test_canonical_guard_blocks_an_alias_to_same_manifest(self):
        alias = self.root / "alias.db"
        alias.symlink_to(self.path)
        database = Manifest(self.path)
        try:
            before = self.file_snapshot(ledger_only=True)
            with self.assertRaises(ScannerError) as caught:
                self.apply(db_path=alias)
            self.assertEqual(caught.exception.code, 3)
            self.assertEqual(self.file_snapshot(ledger_only=True), before)
        finally:
            database.close()

    def test_inherited_guard_survives_parent_close_and_blocks_migration(self):
        database = Manifest(self.path)
        inherited = os.dup(database.fd)
        database.close()
        try:
            before = self.file_snapshot(ledger_only=True)
            with self.assertRaises(ScannerError) as caught:
                self.apply()
            self.assertEqual(caught.exception.code, 3)
            self.assertEqual(self.file_snapshot(ledger_only=True), before)
        finally:
            os.close(inherited)

    def test_dry_run_rejects_live_wal_without_creating_or_updating_sidecars(self):
        connection = sqlite3.connect(str(self.path))
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("UPDATE upload SET attempts=attempts+1 WHERE file_id=1 AND dest_id=1")
            connection.commit()
            self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
            before = self.file_snapshot()
            with self.assertRaises(ScannerError):
                migration.migrate(self.config_path)
            self.assertEqual(self.file_snapshot(), before)
        finally:
            connection.close()

    def test_apply_backs_up_committed_wal_changes_before_rewriting(self):
        connection = sqlite3.connect(str(self.path))
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("UPDATE upload SET attempts=17 WHERE file_id=1 AND dest_id=1")
            connection.commit()
            before = self.rows(connection=connection)
            self.apply()
            after = self.rows(connection=connection)
            self.assert_new_fingerprints(after)
            self.assertEqual(self.without_migrated_fingerprints(after), self.without_migrated_fingerprints(before))
            backups = self.backups()
            self.assertEqual(len(backups), 1)
            self.assertEqual(self.rows(next(iter(backups))), before)
        finally:
            connection.close()

    def test_all_new_fingerprints_with_committed_wal_need_no_proof_or_new_backup(self):
        self.apply()
        self.previous_credentials.unlink()
        existing_backups = self.backups()
        self.assertEqual(len(existing_backups), 1)
        connection = sqlite3.connect(str(self.path))
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("UPDATE upload SET attempts=42 WHERE file_id=1 AND dest_id=1")
            connection.commit()
            self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
            before = self.rows(connection=connection)
            result = migration.migrate(self.config_path, apply=True)
            self.assertFalse(result["applied"])
            self.assertEqual(result["pending_rewrites"], 0)
            self.assertEqual(self.rows(connection=connection), before)
            self.assertEqual(self.backups(), existing_backups)
        finally:
            connection.close()

    def test_migration_uses_only_ledger_and_credentials_not_sources_or_remote(self):
        with mock.patch("sync_scanner.db.scan_source", side_effect=AssertionError("source scan forbidden")), \
                mock.patch.object(Manifest, "observe", side_effect=AssertionError("observation forbidden")), \
                mock.patch("sync_scanner.rclone.Rclone._execute", side_effect=AssertionError("remote forbidden")):
            self.apply()
        self.assert_new_fingerprints(self.rows())

    def test_main_returns_structured_configuration_lock_and_io_errors(self):
        def invoke(options, expected):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(io.StringIO()):
                code = migration.main(["-c", str(self.config_path), "--json"] + options)
            self.assertEqual(code, expected)
            self.assertEqual(json.loads(stream.getvalue())["exit_code"], expected)

        invoke(["--apply"], 2)
        with RunLock(self.config["general"]["lock"]):
            invoke(["--apply", "--previous-rclone-config", str(self.previous_credentials)], 3)
        missing = self.root / "absent-main.db"
        invoke(["--db", str(missing)], 4)
        self.assertFalse(missing.exists())

    def test_script_wrapper_defaults_to_readonly_json_preview(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "migrate-endpoint-fingerprint.py"
        environment = dict(os.environ, PYTHONPATH=str(script.parent.parent / "src"), PYTHONDONTWRITEBYTECODE="1")
        before = self.file_snapshot()
        result = subprocess.run([sys.executable, "-B", str(script), "-c", str(self.config_path), "--json"],
                                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsInstance(json.loads(result.stdout), dict)
        self.assertEqual(self.file_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
