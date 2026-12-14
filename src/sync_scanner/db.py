"""Durable manifest and an in-memory scan shared by plan and run."""

import fcntl
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

from .errors import ConfigError, LockBusy, ScannerError
from .identity import fingerprint as _fingerprint, read_remotes
from .scanner import ScanStats, scan_source
from .schema import GUARD_SCHEMA, RETRY_SCHEMA, SCHEMA


def blacklist_clause(column, blacklist):
    """Return a parameterized exact-path exclusion for a SQL column."""
    values = tuple(blacklist or ())
    if not values:
        return "", ()
    return " AND " + column + " NOT IN (" + ",".join("?" * len(values)) + ")", values


class Manifest:
    def __init__(self, path, readonly=False, create=False, check_integrity=True, wait_for_readers=0):
        self.path = Path(path).resolve()
        self.readonly = readonly
        self.connection = None
        self.guard = None
        exists = self.path.exists()
        if not exists and not create:
            raise ScannerError("manifest 不存在；请先执行 init → parity → adopt")
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # BSD/macOS flock on the database itself conflicts with SQLite's
            # POSIX locks. A canonical, manifest-specific sidecar also protects
            # callers using different configured PID lock paths.
            guard_path = str(self.path) + ".guard"
            if readonly and not os.path.exists(guard_path):
                raise ScannerError("manifest 缺少并发保护文件；请先执行 scan 恢复")
            self.guard = open(guard_path, "rb" if readonly else "a+b")
            deadline = time.monotonic() + wait_for_readers
            while True:
                try:
                    fcntl.flock(self.guard.fileno(), (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if readonly or time.monotonic() >= deadline:
                        raise
                    # Only wait for readers. An exclusive owner (including an
                    # orphaned rclone) must still fail immediately. The CLI
                    # holds RunLock, so the dashboard starts no new reads.
                    fcntl.flock(self.guard.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(self.guard.fileno(), fcntl.LOCK_UN)
                    time.sleep(0.05)
            exists = self.path.exists()
            if readonly:
                wal = Path(str(self.path) + "-wal")
                if wal.exists() and wal.stat().st_size:
                    raise ScannerError("manifest 有未 checkpoint 的 WAL；请先执行 scan 恢复，再运行只读命令")
                uri = "file:" + quote(str(self.path), safe="/") + "?mode=ro&immutable=1"
                self.connection = sqlite3.connect(uri, uri=True)
            else:
                self.connection = sqlite3.connect(str(self.path))
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys=ON")
            self.connection.execute("PRAGMA temp_store=MEMORY")
            self.connection.execute("PRAGMA busy_timeout=0")
            if not exists and create:
                self.connection.executescript(SCHEMA)
            if check_integrity and self.connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ScannerError("manifest 完整性检查失败；拒绝重建数据库")
            self.schema_version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            if self.schema_version not in (1, 2, 3):
                raise ScannerError("manifest schema 不受支持或数据库为空；拒绝自动重建")
            expected = {"source", "destination", "source_dest", "file", "upload", "run", "batch", "batch_item"}
            actual = {r[0] for r in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not expected.issubset(actual):
                raise ScannerError("manifest 缺少数据表；拒绝自动重建")
            if self.schema_version >= 2 and not {"guard_baseline", "guard_file", "guard_hold"}.issubset(actual):
                raise ScannerError("manifest 缺少异常变更保护表；拒绝自动重建")
            if self.schema_version >= 3 and not {"retry_file", "retry_destination"}.issubset(actual):
                raise ScannerError("manifest 缺少重试状态表；拒绝自动重建")
            if not readonly:
                self.connection.execute("PRAGMA journal_mode=WAL")
                self.connection.execute("PRAGMA synchronous=FULL")
                if self.schema_version < 3:
                    # Atomic, additive migration. Never repurpose upload state
                    # as a trusted local baseline without an explicit review.
                    migration = (GUARD_SCHEMA if self.schema_version == 1 else "") + RETRY_SCHEMA
                    self.connection.executescript("BEGIN IMMEDIATE;" + migration + "PRAGMA user_version=3; COMMIT;")
                    self.schema_version = 3
        except BlockingIOError:
            self.close()
            raise LockBusy()
        except Exception:
            self.close()
            raise

    @property
    def conn(self):
        return self.connection

    @property
    def fd(self):
        return self.guard.fileno()

    def close(self):
        try:
            if self.connection:
                try:
                    self.connection.rollback()
                    if not self.readonly:
                        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.DatabaseError:
                    # In particular, don't mask the original corruption error.
                    pass
                finally:
                    self.connection.close()
                    self.connection = None
        finally:
            if self.guard:
                self.guard.close()
                self.guard = None

    def sync_config(self, config, allow_legacy_rebind=False):
        def migration_error(name):
            return ConfigError("%s 仍使用升级前的端点指纹；为保留审批和已上传记录，本次未更新配置。"
                               "请先运行 scripts/migrate-endpoint-fingerprint.py，并提供升级前的 rclone.conf "
                               "证明账号和端点没有改变；确实更换账号时请显式执行 adopt --mode remote。" % name)

        with self.conn:
            # Check the whole config before changing source/destination rows.
            # A legacy hash omitted the account: neither retaining its approval
            # nor replacing it automatically is a safe account migration.
            endpoints = read_remotes(config["general"]["rclone_config"])
            sources = {source["name"]: source for source in config["sources"]}
            signatures = {}
            for dest in config["destinations"]:
                legacy_uploads = {}
                for mapping in dest["maps"]:
                    source = sources[mapping["source"]]
                    sig = _fingerprint(config, source, dest, mapping, endpoints=endpoints)
                    signatures[(source["name"], dest["name"])] = sig
                    old = self.conn.execute("""SELECT sd.fingerprint,sd.source_id FROM source_dest sd
                      JOIN source s ON s.id=sd.source_id JOIN destination d ON d.id=sd.dest_id
                      WHERE s.name=? AND d.name=?""", (source["name"], dest["name"])).fetchone()
                    if not allow_legacy_rebind and old is not None:
                        legacy = _fingerprint(config, source, dest, mapping, legacy=True, endpoints=endpoints)
                        if legacy != sig and old[0] == legacy:
                            raise migration_error("%s/%s" % (dest["name"], source["name"]))
                        if legacy != sig and old[0] == sig:
                            legacy_uploads[legacy] = old[1]
                if legacy_uploads:
                    # A partial migration can update the mapping while leaving
                    # old successful uploads unmatched. Check once per destination
                    # using the existing dest_id index, before any metadata writes.
                    hashes = sorted(legacy_uploads)
                    placeholders = ",".join("?" for _ in hashes)
                    scope = " OR ".join("(u.fingerprint=? AND f.source_id=?)" for _ in hashes)
                    scope_values = tuple(value for sig in hashes for value in (sig, legacy_uploads[sig]))
                    # Only a matching old hash needs the indexed file-id lookup;
                    # unconfigured historical sources must not cause a false block.
                    row = self.conn.execute("""SELECT 1 FROM upload u
                      WHERE u.dest_id=(SELECT id FROM destination WHERE name=?)
                      AND u.fingerprint IN (""" + placeholders + ") AND EXISTS ("
                      "SELECT 1 FROM file f WHERE f.id=u.file_id AND (" + scope + ")) LIMIT 1",
                      (dest["name"],) + tuple(hashes) + scope_values).fetchone()
                    if row is not None:
                        raise migration_error(dest["name"])
            for source in config["sources"]:
                self.conn.execute("""INSERT INTO source(name,local_root) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET
                  device=CASE WHEN source.local_root=excluded.local_root THEN source.device ELSE NULL END,local_root=excluded.local_root""",
                                  (source["name"], source["root"]))
            for dest in config["destinations"]:
                self.conn.execute("INSERT INTO destination(name,remote) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET remote=excluded.remote",
                                  (dest["name"], dest["remote"]))
                for mapping in dest["maps"]:
                    source = sources[mapping["source"]]
                    sid, did = self.ids(source["name"], dest["name"])
                    sig = signatures[(source["name"], dest["name"])]
                    old = self.conn.execute("SELECT fingerprint FROM source_dest WHERE source_id=? AND dest_id=?", (sid, did)).fetchone()
                    if old is None or old[0] != sig:
                        self.conn.execute("INSERT OR REPLACE INTO source_dest(source_id,dest_id,remote_base,fingerprint) VALUES(?,?,?,?)",
                                          (sid, did, mapping["remote_base"], sig))

    def ids(self, source_name, dest_name):
        s = self.conn.execute("SELECT id FROM source WHERE name=?", (source_name,)).fetchone()
        d = self.conn.execute("SELECT id FROM destination WHERE name=?", (dest_name,)).fetchone()
        return (s[0] if s else -1, d[0] if d else -1)

    def gate(self, config, source, dest, mapping, sig=None):
        sid, did = self.ids(source["name"], dest["name"])
        row = self.conn.execute("SELECT * FROM source_dest WHERE source_id=? AND dest_id=?", (sid, did)).fetchone()
        if sig is None:
            sig = _fingerprint(config, source, dest, mapping)
        return bool(row and row["fingerprint"] == sig and row["parity_at"] and row["adopted_at"])

    def guard_baseline_matches(self, source_name, identity):
        if self.schema_version < 2:
            return False
        return self.conn.execute("""SELECT 1 FROM guard_baseline b JOIN source s ON s.id=b.source_id
          WHERE s.name=? AND b.fingerprint=?""", (source_name, identity)).fetchone() is not None

    def observe(self, sources, allow_device_change=False):
        self.conn.executescript("""
        DROP TABLE IF EXISTS temp.observed;
        DROP TABLE IF EXISTS temp.scan_error;
        CREATE TEMP TABLE observed(source TEXT,rel_path TEXT,size INTEGER,mtime_ns INTEGER,inode INTEGER,PRIMARY KEY(source,rel_path));
        CREATE TEMP TABLE scan_error(source TEXT,prefix TEXT);
        """)
        stats = {}
        self.devices = {}
        with self.conn:
            for source in sources:
                try:
                    device = os.stat(source["root"], follow_symlinks=False).st_dev
                except OSError:
                    raise ScannerError("源目录不存在或不可访问: %s" % source["root"])
                old = self.conn.execute("SELECT device,local_root FROM source WHERE name=?", (source["name"],)).fetchone()
                if old and old[1] == source["root"] and old[0] is not None and old[0] != device and not allow_device_change:
                    raise ScannerError("源文件系统设备已变化，可能挂载丢失；确认挂载后执行 adopt: %s" % source["name"])
                self.devices[source["name"]] = device
                stat = ScanStats()
                rows = ((source["name"], f.rel_path, f.size, f.mtime_ns, f.inode)
                        for f in scan_source(source, stat))
                self.conn.executemany("INSERT INTO observed VALUES(?,?,?,?,?)", rows)
                self.conn.executemany("INSERT INTO scan_error VALUES(?,?)", ((source["name"], p) for p in stat.unsafe_prefixes))
                stats[source["name"]] = stat.as_dict()
        return stats

    def scan_changes(self):
        row = self.conn.execute("""SELECT
          SUM(CASE WHEN f.id IS NULL THEN 1 ELSE 0 END) AS new_count,
          SUM(CASE WHEN f.id IS NOT NULL AND (f.size!=o.size OR f.mtime_ns!=o.mtime_ns) THEN 1 ELSE 0 END) AS changed_count
          FROM observed o LEFT JOIN source s ON s.name=o.source
          LEFT JOIN file f ON f.source_id=s.id AND f.rel_path=o.rel_path""").fetchone()
        return {key: row[key] or 0 for key in row.keys()}

    def persist_observation(self, sources):
        now = time.time()
        with self.conn:
            self.conn.execute("""INSERT INTO file(source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen,present)
              SELECT s.id,o.rel_path,o.size,o.mtime_ns,o.inode,?,?,1 FROM observed o JOIN source s ON s.name=o.source WHERE 1
              ON CONFLICT(source_id,rel_path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,
              inode=excluded.inode,last_seen=excluded.last_seen,present=1""", (now, now))
            for source in sources:
                self.conn.execute("UPDATE source SET device=? WHERE name=?", (self.devices[source["name"]], source["name"]))
                self.conn.execute("""UPDATE file SET present=0 WHERE source_id=(SELECT id FROM source WHERE name=?)
                  AND NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=file.rel_path)
                  AND NOT EXISTS(SELECT 1 FROM scan_error e WHERE e.source=? AND
                    (e.prefix='' OR file.rel_path=e.prefix OR substr(file.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))""",
                                  (source["name"], source["name"], source["name"]))
            self.conn.execute("UPDATE upload SET status='missing' WHERE status='ok' AND file_id IN (SELECT id FROM file WHERE present=0)")
            self.conn.execute("""UPDATE upload SET status='ok' WHERE status='missing' AND uploaded_at IS NOT NULL
              AND file_id IN (SELECT id FROM file WHERE present=1 AND file.size=upload.size AND file.mtime_ns=upload.mtime_ns)""")
            # A destination that mirrors deletions has no remote copy left.
            # If the same file appears locally again, it must be uploaded
            # again instead of reusing the old "deleted" evidence.
            self.conn.execute("""UPDATE upload SET status='pending',last_error=NULL
              WHERE status='deleted' AND file_id IN (SELECT id FROM file WHERE present=1)""")

    def candidates(self, source, dest, sig, after=None, limit=-1, order="path", blacklist=()):
        """The sole diff implementation for both preview and execution.

        ``order="size_desc"`` prioritises the largest pending files (using
        rel_path as a stable tie-breaker) so a small number of large files
        cannot be hidden behind a long tail of tiny files. ``after`` is a
        rel_path for path order and a ``(size, rel_path)`` tuple for size order.

        ``blacklist`` contains exact source-relative paths. They are excluded
        in SQL rather than after pagination so a blacklisted file cannot shift
        the cursor or reappear as a "pending" row in status output.
        """
        sid, did = self.ids(source["name"], dest["name"])
        blacklist_sql, blacklist_values = blacklist_clause("o.rel_path", blacklist)
        retry_columns = "0 AS retry_failures,0 AS retry_at,0 AS retry_stopped,NULL AS retry_reason"
        retry_join = ""
        if self.schema_version >= 3:
            retry_columns = "COALESCE(r.failures,0) AS retry_failures,COALESCE(r.next_retry_at,0) AS retry_at,COALESCE(r.stopped,0) AS retry_stopped,r.reason AS retry_reason"
            retry_join = "LEFT JOIN retry_file r ON r.file_id=f.id AND r.dest_id=u.dest_id AND r.fingerprint=u.fingerprint AND r.size=o.size AND r.mtime_ns=o.mtime_ns"
        if order == "size_desc":
            cursor = "AND (? IS NULL OR o.size < ? OR (o.size = ? AND o.rel_path > ?))"
            if after is None:
                cursor_values = (None, 0, 0, "")
            elif isinstance(after, (tuple, list)) and len(after) == 2:
                cursor_values = (after[0], after[0], after[0], after[1])
            else:
                raise ScannerError("size_desc 排序的游标必须是 (size, rel_path)")
            ordering = "ORDER BY o.size DESC, o.rel_path"
        elif order == "path":
            cursor = "AND (? IS NULL OR o.rel_path>?)"
            cursor_values = (after, after)
            ordering = "ORDER BY o.rel_path"
        else:
            raise ScannerError("未知的候选文件排序: %s" % order)
        return self.conn.execute("""SELECT o.*,f.id AS file_id,COALESCE(u.attempts,0) AS attempts,u.status AS upload_status,
          """ + retry_columns + """,
          CASE WHEN f.id IS NULL THEN 'new'
               WHEN u.file_id IS NULL THEN 'pending'
               WHEN u.size!=o.size OR u.mtime_ns!=o.mtime_ns THEN 'changed' ELSE 'pending' END AS reason
          FROM observed o LEFT JOIN file f ON f.source_id=? AND f.rel_path=o.rel_path
          LEFT JOIN upload u ON u.file_id=f.id AND u.dest_id=? AND u.fingerprint=?
          """ + retry_join + """
          WHERE o.source=? AND NOT (u.file_id IS NOT NULL AND u.status IN ('ok','missing')
            AND u.uploaded_at IS NOT NULL AND u.size=o.size AND u.mtime_ns=o.mtime_ns)
          """ + blacklist_sql + " " + cursor + " " + ordering + " LIMIT ?",
                                 (sid, did, sig, source["name"]) + blacklist_values + cursor_values + (limit,))

    def _deletion_scope(self, source, dest, sig, blacklist, recorded):
        """Shared predicate for deletion previews and execution.

        A candidate must have durable copy evidence for this exact mapping and
        version, must be absent from the current complete scan, and must not be
        inside a subtree that could not be read. The observed/scan_error tables
        are populated by plan/run. The read-only Web projection uses the last
        persisted presence recorded by persist_observation instead.
        """
        sid, did = self.ids(source["name"], dest["name"])
        blacklist_sql, blacklist_values = blacklist_clause("f.rel_path", blacklist)
        where = """f.source_id=? AND u.dest_id=? AND u.fingerprint=?
          AND u.status IN ('ok','missing') AND u.uploaded_at IS NOT NULL
          AND u.size=f.size AND u.mtime_ns=f.mtime_ns"""
        values = (sid, did, sig)
        if recorded:
            where += " AND f.present=0"
        else:
            where += """ AND NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=f.rel_path)
          AND NOT EXISTS(SELECT 1 FROM scan_error e WHERE e.source=? AND
            (e.prefix='' OR f.rel_path=e.prefix OR substr(f.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))"""
            values += (source["name"], source["name"])
        return where + blacklist_sql, values + blacklist_values

    def deletion_candidates(self, source, dest, sig, limit=-1, blacklist=(), after=None, *, recorded=False):
        """Files whose remote copy may be deleted under missing_policy=delete.

        ``after`` is a rel_path cursor so one permanently failing path cannot
        block every later path in the same run.
        """
        where, values = self._deletion_scope(source, dest, sig, blacklist, recorded)
        cursor, cursor_values = ("", ()) if after is None else (" AND f.rel_path>?", (after,))
        return self.conn.execute("""SELECT f.id AS file_id,f.rel_path,f.size,f.mtime_ns,
          u.status AS upload_status,u.last_error
          FROM file f JOIN upload u ON u.file_id=f.id WHERE """ + where + cursor +
                                 " ORDER BY f.rel_path LIMIT ?", values + cursor_values + (limit,))

    def deletable_count(self, source, dest, sig, blacklist=(), *, recorded=False):
        where, values = self._deletion_scope(source, dest, sig, blacklist, recorded)
        return self.conn.execute("SELECT count(*) FROM file f JOIN upload u ON u.file_id=f.id WHERE "
                                 + where, values).fetchone()[0]

    def mark_deleted(self, file_id, dest_id):
        """Commit one confirmed remote deletion; returns whether state changed."""
        cursor = self.conn.execute("""UPDATE upload SET status='deleted',last_error=NULL
          WHERE file_id=? AND dest_id=? AND status='missing'""", (file_id, dest_id))
        return cursor.rowcount

    def mark_delete_error(self, file_id, dest_id, message):
        self.conn.execute("""UPDATE upload SET last_error=?
          WHERE file_id=? AND dest_id=? AND status IN ('ok','missing')""",
                          (message, file_id, dest_id))

    def missing_count(self, source_name):
        """Count locally known files absent from the current complete scan."""
        return self.conn.execute("""SELECT count(*) FROM file f JOIN source s ON s.id=f.source_id
          WHERE s.name=? AND NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=s.name AND o.rel_path=f.rel_path)
          AND NOT EXISTS(SELECT 1 FROM scan_error e WHERE e.source=s.name AND
            (e.prefix='' OR f.rel_path=e.prefix OR substr(f.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))""",
                                 (source_name,)).fetchone()[0]

    def observed_sample(self, source_name, limit, inventory_only=False):
        selection = (" AND EXISTS(SELECT 1 FROM inventory i WHERE i.rel_path=observed.rel_path"
                     " AND i.size=observed.size)") if inventory_only else ""
        return self.conn.execute("SELECT * FROM observed WHERE source=?" + selection +
                                 " ORDER BY random() LIMIT ?", (source_name, limit)).fetchall()

    def verified_upload_sample(self, source_name, dest_name, sig, limit):
        sid, did = self.ids(source_name, dest_name)
        return self.conn.execute("""SELECT f.rel_path,u.size,u.mtime_ns,f.inode
          FROM upload u JOIN file f ON f.id=u.file_id
          WHERE f.source_id=? AND f.present=1 AND u.dest_id=? AND u.fingerprint=? AND u.status='ok'
          ORDER BY random() LIMIT ?""", (sid, did, sig, limit)).fetchall()

    def upload_counts(self, source_name, dest_name, sig, blacklist=()):
        """Aggregate the status categories used by the read-only dashboard."""
        sid, did = self.ids(source_name, dest_name)
        blacklist_sql, blacklist_values = blacklist_clause("f.rel_path", blacklist)
        ok_test = ("f.present=1 AND u.status IN ('ok','missing') AND u.uploaded_at IS NOT NULL"
                   " AND f.size=u.size AND f.mtime_ns=u.mtime_ns")
        missing_test = "f.present=0 AND (u.status IS NULL OR u.status!='deleted')"
        deleted_test = "f.present=0 AND u.status='deleted'"
        deletable_test = ("f.present=0 AND u.status IN ('ok','missing') AND u.uploaded_at IS NOT NULL"
                          " AND f.size=u.size AND f.mtime_ns=u.mtime_ns")
        return self.conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(CASE WHEN " + missing_test + " THEN 1 ELSE 0 END),0) AS missing,"
            " COALESCE(SUM(CASE WHEN " + deleted_test + " THEN 1 ELSE 0 END),0) AS deleted,"
            " COALESCE(SUM(CASE WHEN " + deletable_test + " THEN 1 ELSE 0 END),0) AS deletable,"
            " COALESCE(SUM(CASE WHEN COALESCE((" + ok_test + "),0)=1 THEN 1 ELSE 0 END),0) AS ok_count,"
            " COALESCE(SUM(CASE WHEN f.present=1 AND COALESCE((" + ok_test + "),0)=0"
            " AND u.status='error' THEN 1 ELSE 0 END),0) AS failed"
            " FROM file f LEFT JOIN upload u ON u.file_id=f.id AND u.dest_id=? AND u.fingerprint=?"
            " WHERE f.source_id=?" + blacklist_sql, (did, sig, sid) + blacklist_values).fetchone()

    def pending_retry_rows(self, source_name, dest_name, sig, blacklist=()):
        """Rows needed to explain retry state for non-ok files of one mapping."""
        sid, did = self.ids(source_name, dest_name)
        blacklist_sql, blacklist_values = blacklist_clause("f.rel_path", blacklist)
        ok_test = ("f.present=1 AND u.status IN ('ok','missing') AND u.uploaded_at IS NOT NULL"
                   " AND f.size=u.size AND f.mtime_ns=u.mtime_ns")
        retry_columns = "0 AS retry_failures,0 AS retry_at,0 AS retry_stopped,NULL AS retry_reason"
        retry_join = ""
        if self.schema_version >= 3:
            retry_columns = "COALESCE(r.failures,0) AS retry_failures,COALESCE(r.next_retry_at,0) AS retry_at,COALESCE(r.stopped,0) AS retry_stopped,r.reason AS retry_reason"
            retry_join = "LEFT JOIN retry_file r ON r.file_id=f.id AND r.dest_id=u.dest_id AND r.fingerprint=u.fingerprint AND r.size=f.size AND r.mtime_ns=f.mtime_ns"
        return self.conn.execute("""SELECT f.rel_path,u.status,
          """ + retry_columns + """ FROM file f LEFT JOIN upload u ON u.file_id=f.id AND u.dest_id=? AND u.fingerprint=?
          """ + retry_join + " WHERE f.source_id=? AND f.present=1 AND COALESCE((" + ok_test + "),0)=0"
          + blacklist_sql, (did, sig, sid) + blacklist_values)

    def remote_only_count(self, source_name, dest_name):
        sid, did = self.ids(source_name, dest_name)
        return self.conn.execute("SELECT count(*) FROM remote_only WHERE source_id=? AND dest_id=?",
                                 (sid, did)).fetchone()[0]

    def last_run(self):
        return self.conn.execute("SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()

    def verification_summaries(self):
        rows = self.conn.execute("""SELECT CASE WHEN length(CAST(summary AS BLOB)) <= 131072 THEN summary END
                                  FROM run WHERE id > (SELECT max(id) FROM run) - 2000
                                  AND command='verify' AND finished_at IS NOT NULL
                                  ORDER BY id DESC LIMIT 50""")
        for row in rows:
            if row[0]:
                try:
                    summary = json.loads(row[0], parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
                except (ValueError, RecursionError):
                    continue
                if isinstance(summary, dict):
                    yield summary

    def running_batch_logs(self):
        return [row[0] for row in self.conn.execute("SELECT log_path FROM batch WHERE status='running'")]

    def mark_ok(self, file_id, dest_id, sig, size, mtime_ns):
        self.conn.execute("""INSERT INTO upload(file_id,dest_id,fingerprint,size,mtime_ns,uploaded_at,status)
          VALUES(?,?,?,?,?,?,'ok') ON CONFLICT(file_id,dest_id) DO UPDATE SET
          fingerprint=excluded.fingerprint,size=excluded.size,mtime_ns=excluded.mtime_ns,
          uploaded_at=excluded.uploaded_at,status='ok',last_error=NULL""",
                          (file_id, dest_id, sig, size, mtime_ns, time.time()))
        if self.schema_version >= 3:
            self.conn.execute("DELETE FROM retry_file WHERE file_id=? AND dest_id=?", (file_id, dest_id))

    def start_run(self, command):
        with self.conn:
            self.conn.execute("UPDATE run SET status='interrupted',finished_at=? WHERE finished_at IS NULL", (time.time(),))
            cur = self.conn.execute("INSERT INTO run(command,started_at,status) VALUES(?,?,'running')", (command, time.time()))
        return cur.lastrowid

    def finish_run(self, run_id, result):
        dests = result.get("destinations", {})
        with self.conn:
            self.conn.execute("""UPDATE run SET finished_at=?,status=?,scanned=?,new_count=?,changed_count=?,missing_count=?,
              uploaded_count=?,uploaded_bytes=?,error_count=?,summary=? WHERE id=?""",
                              (time.time(), result["status"], sum(s.get("files", 0) for s in result.get("sources", {}).values()),
                               result.get("new_count", 0), result.get("changed_count", 0), result.get("missing_count", 0),
                               sum(d.get("uploaded", 0) for d in dests.values()), sum(d.get("bytes", 0) for d in dests.values()),
                               sum(d.get("failed", 0) + d.get("delete_failed", 0) for d in dests.values())
                               + sum(s.get("errors", 0) for s in result.get("sources", {}).values()),
                               json.dumps(result, ensure_ascii=False), run_id))
            for name, data in dests.items():
                did = self.conn.execute("SELECT id FROM destination WHERE name=?", (name,)).fetchone()[0]
                self.conn.execute("INSERT OR REPLACE INTO run_dest VALUES(?,?,?,?,?,?)",
                                  (run_id, did, data.get("planned", 0), data.get("uploaded", 0), data.get("failed", 0), data.get("bytes", 0)))
