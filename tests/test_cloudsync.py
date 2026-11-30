"""Cloud Sync index adoption: exact metadata matches only."""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sync_scanner import cloudsync
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.runtime import RunArtifacts
from sync_scanner.service import Service
from sync_scanner.errors import ScannerError


CONFIG_SCHEMA = """
CREATE TABLE session_table (id INTEGER PRIMARY KEY AUTOINCREMENT, share_name TEXT NOT NULL,
 server_folder_path TEXT NOT NULL, removed_time DATETIME);
"""
EVENT_SCHEMA = """
CREATE TABLE event_info (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, file_type INTEGER NOT NULL,
 is_exist INTEGER NOT NULL, local_mtime INTEGER NOT NULL, mtime INTEGER NOT NULL,
 local_file_size INTEGER NOT NULL, file_size INTEGER NOT NULL);
"""


def build_cloudsync(base, rows, share_name="homes", remote_base="/Backup/DSM", session=32):
    root = Path(base) / "cloudsync"
    (root / "db").mkdir(parents=True)
    (root / "session" / str(session)).mkdir(parents=True)
    connection = sqlite3.connect(str(root / "db" / "config.sqlite"))
    connection.executescript(CONFIG_SCHEMA)
    connection.execute("INSERT INTO session_table(id,share_name,server_folder_path) VALUES(?,?,?)",
                       (session, share_name, remote_base))
    connection.commit()
    connection.close()
    connection = sqlite3.connect(str(root / "session" / str(session) / "event-db.sqlite"))
    connection.executescript(EVENT_SCHEMA)
    connection.executemany("INSERT INTO event_info(path,file_type,is_exist,local_mtime,mtime,"
                           "local_file_size,file_size) VALUES(?,?,?,?,?,?,?)", rows)
    connection.commit()
    connection.close()
    return str(root)


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.sizes = {"dir/a.txt": 7, "new.txt": 3}

    def stat(self, dest, mapping, rel):
        self.calls.append(("stat", rel))
        if rel not in self.sizes:
            return None
        return {"Size": self.sizes[rel], "IsDir": False}

    def list_files(self, dest, mapping):
        raise AssertionError("cloud-sync adopt must not list the remote")


class CloudSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.local = self.base / "local"
        (self.local / "dir").mkdir(parents=True)
        self.file = self.local / "dir" / "a.txt"
        self.file.write_bytes(b"content")
        self.new = self.local / "new.txt"
        self.new.write_bytes(b"new")
        stat = self.file.stat()
        self.mtime = int(stat.st_mtime)
        self.rows = [
            ("/dir", 1, 1, self.mtime, self.mtime, 0, 0),
            ("/dir/a.txt", 0, 1, self.mtime, self.mtime + 5, stat.st_size, stat.st_size),
            ("/gone.txt", 0, 1, self.mtime, self.mtime, 3, 3),
            ("/unfinished.txt", 0, 1, self.mtime, self.mtime, 10, 4),
        ]
        self.cloudsync = build_cloudsync(self.base, self.rows, share_name=self.local.name)
        conf = self.base / "rclone.conf"
        conf.write_text("[one]\ntype = webdav\nurl = http://localhost:8080\n")
        conf.chmod(0o600)
        self.raw = {"general": {"db": str(self.base / "state.db"), "log_dir": str(self.base / "logs"),
                                "lock": str(self.base / "lock"), "rclone": "rclone",
                                "rclone_config": str(conf)},
                    "sources": [{"name": "homes", "root": str(self.local)}],
                    "destinations": [{"name": "one", "remote": "one",
                                      "maps": [{"source": "homes", "remote_base": "/Backup/DSM"}]}]}
        config_file = self.base / "config.json"
        config_file.write_text(json.dumps(self.raw))
        self.config = load_config(config_file)
        self.db = Manifest(self.config["general"]["db"], create=True)
        self.db.sync_config(self.config)
        self.service = Service(self.config, self.db, FakeTransport(),
                               RunArtifacts(self.base / "logs", 30))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_locate_and_iterate(self):
        session = cloudsync.locate_session(self.cloudsync, str(self.local), "/Backup/DSM")
        self.assertEqual(session, 32)
        entries = list(cloudsync.iter_entries(self.cloudsync, session))
        self.assertIn(("dir/a.txt", self.mtime, 7, 7), entries)
        self.assertNotIn("/dir", [e[0] for e in entries])
        with self.assertRaises(ScannerError):
            cloudsync.locate_session(self.cloudsync, str(self.local), "/wrong")

    def test_adopt_only_exact_local_matches(self):
        result = self.service.adopt(self.config["destinations"], "cloud-sync", 1,
                                    cloudsync_dir=self.cloudsync)
        self.assertEqual(result["exit_code"], 0, result)
        detail = result["destinations"]["one"]["sources"]["homes"]
        self.assertEqual(detail["matched"], 1)
        self.assertEqual(detail["local_only"], 1)  # new.txt
        self.assertEqual(detail["db_only"], 1)  # gone.txt
        self.assertEqual(detail["cloud_sync_unfinished"], 1)
        plan = self.service.plan(self.config["destinations"], limit=10)
        self.assertEqual(plan["destinations"]["one"]["planned"], 1)
        row = plan["destinations"]["one"]["files"][0]
        self.assertEqual(row["path"], "new.txt")

    def test_stable_wal_is_read_without_writing_source_files(self):
        path = Path(self.cloudsync) / "session" / "32" / "event-db.sqlite"
        connection = sqlite3.connect(str(path))
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("INSERT INTO event_info(path,file_type,is_exist,local_mtime,mtime,local_file_size,file_size) VALUES(?,0,1,?,?,3,3)",
                               ("/new.txt", int(self.new.stat().st_mtime), self.mtime))
            connection.commit()

            def snapshot():
                return {item.name: (hashlib.sha256(item.read_bytes()).hexdigest(),
                                    item.stat().st_size, item.stat().st_mtime_ns,
                                    item.stat().st_ctime_ns)
                        for item in path.parent.iterdir() if item.is_file()}

            before = snapshot()
            entries = list(cloudsync.iter_entries(self.cloudsync, 32))
            self.assertIn(("new.txt", int(self.new.stat().st_mtime), 3, 3), entries)
            self.assertEqual(snapshot(), before)
        finally:
            connection.close()

    def test_checkpoint_during_copy_cannot_mix_database_generations(self):
        directory = self.base / "race"
        directory.mkdir()
        path = directory / "event-db.sqlite"
        connection = sqlite3.connect(str(path))
        try:
            connection.execute("PRAGMA page_size=512")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE event_info(id INTEGER PRIMARY KEY,path TEXT,is_exist INTEGER,local_mtime INTEGER)")
            # Put the deleted entry and the later change on different pages.
            connection.executemany("INSERT INTO event_info VALUES(?,?,1,1)",
                                   ((number, "/%s%s" % (number, "x" * 150)) for number in range(1, 501)))
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("UPDATE event_info SET is_exist=0 WHERE id=1")
            connection.commit()
            original = cloudsync._copy_file

            def checkpoint_after_main(source, target, expected):
                original(source, target, expected)
                if source == str(path):
                    # An unchecked main-A + WAL-C copy is internally valid,
                    # yet incorrectly restores id=1 to is_exist=1.
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    connection.execute("UPDATE event_info SET local_mtime=2 WHERE id=500")
                    connection.commit()

            with mock.patch.object(cloudsync, "_copy_file", side_effect=checkpoint_after_main):
                with self.assertRaisesRegex(ScannerError, "变化"):
                    cloudsync._copy_database(str(directory), path.name, str(self.base / "mixed.sqlite"))
            self.assertEqual(connection.execute("SELECT is_exist FROM event_info WHERE id=1").fetchone()[0], 0)
        finally:
            connection.close()

    def test_index_symlinks_and_active_rollback_journal_are_rejected(self):
        path = Path(self.cloudsync) / "session" / "32" / "event-db.sqlite"
        companion = Path(str(path) + "-wal")
        other = self.base / "other-file"
        other.write_bytes(b"private other data")
        companion.symlink_to(other)
        with self.assertRaisesRegex(ScannerError, "符号链接"):
            list(cloudsync.iter_entries(self.cloudsync, 32))
        self.assertEqual(other.read_bytes(), b"private other data")
        companion.unlink()
        journal = Path(str(path) + "-journal")
        journal.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"x" * 1024)
        with self.assertRaisesRegex(ScannerError, "活动事务日志"):
            list(cloudsync.iter_entries(self.cloudsync, 32))
        # SQLite's PERSIST mode keeps a zeroed, inactive journal.
        journal.write_bytes(b"\x00" * 1024)
        self.assertIn(("dir/a.txt", self.mtime, 7, 7), list(cloudsync.iter_entries(self.cloudsync, 32)))
        backup = path.with_name("real-index.sqlite")
        path.rename(backup)
        path.symlink_to(backup)
        with self.assertRaisesRegex(ScannerError, "符号链接"):
            list(cloudsync.iter_entries(self.cloudsync, 32))

    def test_invalid_metadata_has_a_cloud_sync_error(self):
        path = Path(self.cloudsync) / "session" / "32" / "event-db.sqlite"
        connection = sqlite3.connect(str(path))
        connection.execute("DROP TABLE event_info")
        connection.executescript(EVENT_SCHEMA.replace(" NOT NULL", ""))
        connection.commit()
        connection.close()
        for field in ("local_mtime", "local_file_size", "file_size"):
            values = (None, "not-a-number", 1.5) if field == "local_mtime" else (None, -1, "not-a-number", 1.5)
            for value in values:
                with self.subTest(field=field, value=value):
                    connection = sqlite3.connect(str(path))
                    connection.execute("DELETE FROM event_info")
                    connection.execute("INSERT INTO event_info(path,file_type,is_exist,local_mtime,mtime,local_file_size,file_size) VALUES('/dir/a.txt',0,1,1,1,7,7)")
                    connection.execute("UPDATE event_info SET %s=?" % field, (value,))
                    connection.commit()
                    connection.close()
                    with self.assertRaisesRegex(ScannerError, "Cloud Sync 索引含无效"):
                        list(cloudsync.iter_entries(self.cloudsync, 32))
        for session in (None, -1, "../32", True):
            with self.subTest(session=session), self.assertRaises(ScannerError):
                list(cloudsync.iter_entries(self.cloudsync, session))

    def test_negative_unix_mtime_can_be_adopted(self):
        path = Path(self.cloudsync) / "session" / "32" / "event-db.sqlite"
        connection = sqlite3.connect(str(path))
        connection.execute("UPDATE event_info SET local_mtime=-1 WHERE path='/dir/a.txt'")
        connection.commit()
        connection.close()
        metadata = self.file.stat()
        os.utime(self.file, ns=(metadata.st_atime_ns, -1000000000))
        self.assertIn(("dir/a.txt", -1, 7, 7), list(cloudsync.iter_entries(self.cloudsync, 32)))
        result = self.service.adopt(self.config["destinations"], "cloud-sync", 1, cloudsync_dir=self.cloudsync)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["sources"]["homes"]["matched"], 1)

    def test_corrupt_or_incompatible_index_is_not_a_manifest_error(self):
        event = Path(self.cloudsync) / "session" / "32" / "event-db.sqlite"
        event.write_bytes(b"not a SQLite index")
        with self.assertRaisesRegex(ScannerError, "Cloud Sync 文件索引"):
            list(cloudsync.iter_entries(self.cloudsync, 32))
        config = Path(self.cloudsync) / "db" / "config.sqlite"
        connection = sqlite3.connect(str(config))
        connection.execute("DROP TABLE session_table")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(ScannerError, "Cloud Sync 会话索引"):
            cloudsync.locate_session(self.cloudsync, str(self.local), "/Backup/DSM")

    def test_repeated_cloud_sync_adopt_retains_newer_upload_evidence(self):
        destinations = self.config["destinations"]
        first = self.service.adopt(destinations, "cloud-sync", 1, cloudsync_dir=self.cloudsync)
        self.assertEqual(first["exit_code"], 0, first)
        source, dest = self.config["sources"][0], destinations[0]
        mapping = dest["maps"][0]
        sid, did = self.db.ids(source["name"], dest["name"])
        row = self.db.conn.execute("SELECT * FROM file WHERE source_id=? AND rel_path='new.txt'", (sid,)).fetchone()
        with self.db.conn:
            self.db.mark_ok(row["id"], did, fingerprint(self.config, source, dest, mapping), row["size"], row["mtime_ns"])
        second = self.service.adopt(destinations, "cloud-sync", 1, cloudsync_dir=self.cloudsync)
        self.assertEqual(second["exit_code"], 0, second)
        self.assertEqual(self.service.plan(destinations)["destinations"]["one"]["planned"], 0)

    def test_cloud_sync_adoption_consumes_inventory_incrementally(self):
        def inventory(directory, session):
            yield "dir/a.txt", self.mtime, 7, 7
            self.assertEqual(self.db.conn.execute("SELECT count(*) FROM cs_inventory").fetchone()[0], 1)
            yield "new.txt", int(self.new.stat().st_mtime), 3, 3
            self.assertEqual(self.db.conn.execute("SELECT count(*) FROM cs_inventory").fetchone()[0], 2)
            yield "unfinished.txt", self.mtime, 10, 4

        with mock.patch.object(cloudsync, "iter_entries", side_effect=inventory):
            result = self.service.adopt(self.config["destinations"], "cloud-sync", 1, cloudsync_dir=self.cloudsync)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["destinations"]["one"]["sources"]["homes"]["cloud_sync_unfinished"], 1)
        self.assertEqual(self.service.plan(self.config["destinations"])["destinations"]["one"]["planned"], 0)


if __name__ == "__main__":
    unittest.main()
