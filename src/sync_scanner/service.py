"""Command workflows. Remote enumeration is confined to adoption."""

import hashlib
import os
import time

from . import cloudsync
from .config import parse_duration, parse_size
from .change_guard import ChangeGuard
from .db import fingerprint
from .errors import ConfigError, ScannerError
from .rclone import read_log
from .retry import RetryState, classify_error
from .rotation import remaining_day
from .scanner import safe_open, safe_stat


def selected_destinations(config, name=None):
    result = [d for d in config["destinations"] if name is None or d["name"] == name]
    if not result:
        raise ConfigError("未知 destination: %s" % name)
    return result


def selected_sources(config, destinations):
    names = {m["source"] for d in destinations for m in d["maps"]}
    return [s for s in config["sources"] if s["name"] in names]


def unchanged(info, row):
    return info.size == row["size"] and info.mtime_ns == row["mtime_ns"] and info.inode == row["inode"]


def valid_remote_path(path):
    return (isinstance(path, str) and path and not path.startswith("/")
            and all(p not in ("", ".", "..") for p in path.split("/"))
            and not any(c in path for c in ("\x00", "\r", "\n")))


class Service:
    def __init__(self, config, manifest, transport=None, artifacts=None, clock=None):
        self.config = config
        self.db = manifest
        self.transport = transport
        self.artifacts = artifacts
        self.sources = {s["name"]: s for s in config["sources"]}
        self.change_guard = ChangeGuard(config, manifest)
        self.clock = clock or time
        self.retry = RetryState(config, manifest, self.clock)

    def _blacklist(self):
        """Exact source-relative paths that must never enter an upload batch."""
        return tuple(self.config["general"].get("blacklist", ()))

    def _blacklist_sql(self, column):
        """Return a parameterized SQL suffix for status-count queries."""
        blacklist = self._blacklist()
        if not blacklist:
            return "", ()
        return " AND " + column + " NOT IN (" + ",".join("?" * len(blacklist)) + ")", blacklist

    def observe(self, destinations):
        sources = self.config["sources"] if self.change_guard.active else selected_sources(self.config, destinations)
        return self.db.observe(sources)

    def plan(self, destinations, limit=0, observe=True):
        stats = self.observe(destinations) if observe else {}
        result = {"sources": stats, "destinations": {}, "warnings": [], "exit_code": 0}
        result.update(self.db.scan_changes())
        max_file = self.config["general"].get("max_file_size")
        max_file = parse_size(max_file) if max_file else None
        for dest in destinations:
            report = {"planned": 0, "bytes": 0, "retries": 0, "missing": 0,
                      "blocked": False, "sources": {}, "files": [], "oversized": 0, "large_files": 0}
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                sig = fingerprint(self.config, source, dest, mapping)
                entry = {"planned": 0, "bytes": 0, "retries": 0,
                         "ready": self.db.gate(self.config, source, dest, mapping)}
                report["blocked"] = report["blocked"] or not entry["ready"]
                for row in self.db.candidates(source, dest, sig,
                                              order=self.config["general"].get("upload_order", "path"),
                                              blacklist=self._blacklist()):
                    entry["planned"] += 1
                    entry["bytes"] += row["size"]
                    entry["retries"] += int(row["attempts"] > 0)
                    report["oversized"] += int(max_file is not None and row["size"] > max_file)
                    report["large_files"] += int(row["size"] >= 1024 ** 3)
                    if len(report["files"]) < limit:
                        report["files"].append({"source": source["name"], "path": row["rel_path"],
                                                "size": row["size"], "reason": row["reason"]})
                sid, _ = self.db.ids(source["name"], dest["name"])
                entry["missing"] = self.db.conn.execute("""SELECT count(*) FROM file f WHERE source_id=?
                  AND NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=f.rel_path)
                  AND NOT EXISTS(SELECT 1 FROM scan_error e WHERE e.source=? AND
                    (e.prefix='' OR f.rel_path=e.prefix OR substr(f.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))""",
                                                        (sid, source["name"], source["name"])).fetchone()[0]
                report["sources"][source["name"]] = entry
                for field in ("planned", "bytes", "retries", "missing"):
                    report[field] += entry[field]
            result["destinations"][dest["name"]] = report
            if report["blocked"]:
                result["warnings"].append("%s 有映射尚未通过 parity/adopt，run 会阻止此映射上传" % dest["name"])
            if report["oversized"]:
                result["warnings"].append("%s 有 %d 个文件超过 max_file_size，将保持 pending" % (dest["name"], report["oversized"]))
            if report["large_files"]:
                result["warnings"].append("%s 有 %d 个待传文件达到 1 GiB；请核对预算或显式设置 max_file_size" % (dest["name"], report["large_files"]))
            report.update(self._retry_summary(dest, limit))
        for stats_for_source in stats.values():
            result["warnings"].extend(stats_for_source["warnings"])
            if stats_for_source["errors"]:
                result["exit_code"] = 1
        result["missing_count"] = self._missing_count(destinations)
        result["change_guard"] = self.change_guard.evaluate(stats)
        if result["change_guard"]["blocked"]:
            result["exit_code"] = 5
        return result

    def _retry_summary(self, dest, limit=20, excluded=()):
        summary = {"ready": 0, "retry_waiting": 0, "retry_stopped": 0, "retry_files": [], "next_retry_at": None}
        gate = self.retry.destination_state(dest)
        summary["retry_destination"] = gate
        due = None
        for mapping in dest["maps"]:
            source = self.sources[mapping["source"]]
            sig = fingerprint(self.config, source, dest, mapping)
            for row in self.db.candidates(source, dest, sig,
                                          order=self.config["general"].get("upload_order", "path"),
                                          blacklist=self._blacklist()):
                state = self.retry.state(row, gate)
                summary[{"ready": "ready", "waiting": "retry_waiting", "stopped": "retry_stopped"}[state]] += 1
                if state != "stopped" and (source["name"], row["rel_path"]) not in excluded and (row["retry_failures"] or gate["state"] == "waiting"):
                    retry_at = max(row["retry_at"], gate["next_retry_at"] or 0)
                    due = min(due, retry_at) if due is not None else retry_at
                if (row["retry_failures"] or state != "ready") and len(summary["retry_files"]) < limit:
                    summary["retry_files"].append({"source": source["name"], "path": row["rel_path"], "state": state,
                        "attempts": row["retry_failures"], "next_retry_at": max(row["retry_at"], gate["next_retry_at"] or 0),
                        "reason": gate["reason"] if gate["state"] != "ready" else row["retry_reason"]})
        summary["next_retry_at"] = due
        return summary

    def _missing_count(self, destinations):
        total = 0
        for source in selected_sources(self.config, destinations):
            total += self.db.conn.execute("""SELECT count(*) FROM file f JOIN source s ON s.id=f.source_id
                WHERE s.name=? AND NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=s.name AND o.rel_path=f.rel_path)
                AND NOT EXISTS(SELECT 1 FROM scan_error e WHERE e.source=s.name AND
                  (e.prefix='' OR f.rel_path=e.prefix OR substr(f.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))""",
                                         (source["name"],)).fetchone()[0]
        return total

    def _parity_pair(self, source, dest, mapping, sample, from_inventory=False):
        selection = " AND EXISTS(SELECT 1 FROM inventory i WHERE i.rel_path=observed.rel_path AND i.size=observed.size)" if from_inventory else ""
        rows = self.db.conn.execute("SELECT * FROM observed WHERE source=?" + selection + " ORDER BY random() LIMIT ?",
                                    (source["name"], sample)).fetchall()
        report = {"checked": len(rows), "passed": 0, "failed": 0, "errors": []}
        if not rows:
            report["errors"].append("没有可校验的本地文件，不能证明映射正确")
            report["failed"] = 1
        for row in rows:
            try:
                remote = self.transport.stat(dest, mapping, row["rel_path"])
                local = safe_stat(source["root"], row["rel_path"])
                if remote is None or remote.get("IsDir", False) or remote.get("Size") != row["size"] or not unchanged(local, row):
                    raise ScannerError("远端不存在、尺寸不匹配或本地文件已变化", 1)
                report["passed"] += 1
            except ScannerError as exc:
                report["failed"] += 1
                if len(report["errors"]) < 20:
                    report["errors"].append("%s: %s" % (row["rel_path"], exc))
        report["pass_rate"] = report["passed"] / report["checked"] if report["checked"] else 0
        sid, did = self.db.ids(source["name"], dest["name"])
        with self.db.conn:
            self.db.conn.execute("UPDATE source_dest SET parity_at=? WHERE source_id=? AND dest_id=?",
                                 (time.time() if report["failed"] == 0 else None, sid, did))
        return report

    def parity(self, destinations, sample):
        stats = self.observe(destinations)
        result = {"sources": stats, "destinations": {}, "exit_code": 0}
        for dest in destinations:
            report = {"sources": {}, "checked": 0, "passed": 0, "failed": 0}
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                pair = self._parity_pair(source, dest, mapping, sample)
                if stats[source["name"]]["errors"]:
                    pair["failed"] += stats[source["name"]]["errors"]
                    sid, did = self.db.ids(source["name"], dest["name"])
                    with self.db.conn:
                        self.db.conn.execute("UPDATE source_dest SET parity_at=NULL WHERE source_id=? AND dest_id=?", (sid, did))
                report["sources"][source["name"]] = pair
                for key in ("checked", "passed", "failed"):
                    report[key] += pair[key]
            result["destinations"][dest["name"]] = report
            if report["failed"]:
                result["exit_code"] = 1
        return result

    def adopt(self, destinations, mode, sample, cloudsync_dir=None, cloudsync_session=None):
        stats = self.db.observe(selected_sources(self.config, destinations), allow_device_change=True)
        result = {"sources": stats, "destinations": {}, "exit_code": 0}
        # Remote adoption may reuse a matching prior parity approval. Otherwise
        # newly added local files would make the required local_only state
        # impossible to initialize. Assume mode always performs fresh sampling.
        for dest in destinations:
            report = {"sources": {}, "failed": 0}
            result["destinations"][dest["name"]] = report
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                sid, did = self.db.ids(source["name"], dest["name"])
                approval = self.db.conn.execute("SELECT parity_at FROM source_dest WHERE source_id=? AND dest_id=?", (sid, did)).fetchone()
                with self.db.conn:
                    self.db.conn.execute("UPDATE source_dest SET adopted_at=NULL WHERE source_id=? AND dest_id=?", (sid, did))
                if mode == "remote" and approval and approval[0]:
                    pair = {"checked": 0, "passed": 0, "failed": 0, "errors": [], "parity_reused": True}
                elif mode in ("remote", "cloud-sync"):
                    # First adoption validates a sample from the actual
                    # intersection after listing, allowing local-only files.
                    pair = {"checked": 0, "passed": 0, "failed": 0, "errors": [], "parity_pending": True}
                else:
                    pair = self._parity_pair(source, dest, mapping, sample)
                if stats[source["name"]]["errors"]:
                    pair["failed"] += stats[source["name"]]["errors"]
                    pair["errors"].append("本地扫描不完整，禁止接管")
                report["sources"][source["name"]] = pair
                report["failed"] += pair["failed"]
                if pair["failed"]:
                    result["exit_code"] = 1
        self.db.persist_observation(selected_sources(self.config, destinations))
        for dest in destinations:
            report = result["destinations"][dest["name"]]
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                pair = report["sources"][source["name"]]
                if pair["failed"]:
                    continue
                sid, did = self.db.ids(source["name"], dest["name"])
                sig = fingerprint(self.config, source, dest, mapping)
                try:
                    self.db.conn.executescript("DROP TABLE IF EXISTS temp.inventory; CREATE TEMP TABLE inventory(rel_path TEXT PRIMARY KEY,size INTEGER NOT NULL);")
                    if mode == "remote":
                        with self.db.conn:
                            for item in self.transport.list_files(dest, mapping):
                                path, size = item.get("Path"), item.get("Size")
                                if not valid_remote_path(path) or isinstance(size, bool) or not isinstance(size, int) or size < 0 or item.get("IsDir", False):
                                    raise ScannerError("远端清单含无效路径或尺寸；本次接管未提交", 1)
                                try:
                                    self.db.conn.execute("INSERT INTO inventory VALUES(?,?)", (path, size))
                                except Exception as exc:
                                    raise ScannerError("远端清单有重复或无效条目；本次接管未提交", 1) from exc
                        if pair.pop("parity_pending", False):
                            validated = self._parity_pair(source, dest, mapping, sample, from_inventory=True)
                            pair.update(validated)
                            pair["parity_from_inventory"] = True
                            if pair["failed"]:
                                report["failed"] += pair["failed"]
                                result["exit_code"] = 1
                                continue
                    elif mode == "cloud-sync":
                        if not cloudsync_dir:
                            raise ConfigError("cloud-sync 模式需要 --cloudsync-dir")
                        session_id = (cloudsync_session or {}).get(source["name"]) or cloudsync.locate_session(
                            cloudsync_dir, source["root"], mapping["remote_base"])
                        pair["cloud_sync_session"] = session_id
                        with self.db.conn:
                            self.db.conn.execute("DROP TABLE IF EXISTS temp.cs_inventory")
                            self.db.conn.execute("""CREATE TEMP TABLE cs_inventory(
                              rel_path TEXT PRIMARY KEY, size INTEGER NOT NULL,
                              mtime INTEGER NOT NULL)""")
                            skipped = 0

                            def inventory_rows():
                                nonlocal skipped
                                for rel_path, local_mtime, local_size, remote_size in cloudsync.iter_entries(cloudsync_dir, session_id):
                                    if not valid_remote_path(rel_path):
                                        raise ScannerError("Cloud Sync 索引含无效路径: {!r}".format(rel_path), 1)
                                    if local_size != remote_size:
                                        # The last Cloud Sync attempt did not finish.
                                        skipped += 1
                                        continue
                                    yield (rel_path, remote_size, local_mtime)

                            self.db.conn.executemany(
                                "INSERT OR IGNORE INTO cs_inventory VALUES(?,?,?)", inventory_rows())
                            # Only an exact local metadata match proves the
                            # current bytes are the ones Cloud Sync uploaded.
                            self.db.conn.execute("""INSERT INTO inventory
                              SELECT c.rel_path,c.size FROM cs_inventory c JOIN observed o
                              ON o.source=? AND o.rel_path=c.rel_path AND o.size=c.size
                              AND o.mtime_ns/1000000000=c.mtime""", (source["name"],))
                        pair["cloud_sync_unfinished"] = skipped
                        if pair.pop("parity_pending", False):
                            # Validate the mapping against files Cloud Sync
                            # claims to have uploaded, not against new files.
                            validated = self._parity_pair(source, dest, mapping, sample, from_inventory=True)
                            pair.update(validated)
                            pair["parity_from_inventory"] = True
                            if pair["failed"]:
                                report["failed"] += pair["failed"]
                                result["exit_code"] = 1
                                continue
                    else:
                        with self.db.conn:
                            self.db.conn.execute("INSERT INTO inventory SELECT rel_path,size FROM observed WHERE source=?", (source["name"],))
                    # A complete inventory is required before any approval/state is committed.
                    with self.db.conn:
                        counts = self.db.conn.execute("""SELECT
                          COALESCE(SUM(CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN i.rel_path IS NULL THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN i.rel_path IS NOT NULL AND i.size!=o.size THEN 1 ELSE 0 END),0)
                          FROM observed o LEFT JOIN inventory i ON i.rel_path=o.rel_path WHERE o.source=?""", (source["name"],)).fetchone()
                        pair.update(dict(zip(("matched", "local_only", "size_mismatch"), counts)))
                        pair["remote_only"] = self.db.conn.execute("SELECT count(*) FROM inventory i WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=i.rel_path)", (source["name"],)).fetchone()[0]
                        if mode == "cloud-sync":
                            # Cloud Sync's index may predate uploads proven by
                            # this tool. Preserve those current-version records;
                            # the index alone cannot revoke durable copy evidence.
                            self.db.conn.execute("""DELETE FROM upload
                              WHERE dest_id=? AND file_id IN (SELECT id FROM file WHERE source_id=?)
                              AND NOT (status='ok' AND fingerprint=? AND uploaded_at IS NOT NULL
                                AND EXISTS(SELECT 1 FROM observed o JOIN file f
                                  ON f.source_id=? AND f.rel_path=o.rel_path
                                  WHERE f.id=upload.file_id AND o.size=upload.size AND o.mtime_ns=upload.mtime_ns))""",
                                                 (did, sid, sig, sid))
                        else:
                            # A fresh remote inventory is authoritative. Missing
                            # or resized remote files must become pending even if
                            # they were uploaded successfully in an earlier run.
                            self.db.conn.execute("""DELETE FROM upload WHERE dest_id=?
                              AND file_id IN (SELECT id FROM file WHERE source_id=?)""", (did, sid))
                        self.db.conn.execute("""INSERT OR IGNORE INTO upload(file_id,dest_id,fingerprint,size,mtime_ns,uploaded_at,status)
                          SELECT f.id,?,?,o.size,o.mtime_ns,
                            CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN ? ELSE NULL END,
                            CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN 'ok' ELSE 'pending' END
                          FROM observed o JOIN file f ON f.source_id=? AND f.rel_path=o.rel_path
                          LEFT JOIN inventory i ON i.rel_path=o.rel_path WHERE o.source=?""",
                                             (did, sig, time.time(), sid, source["name"]))
                        self.db.conn.execute("DELETE FROM remote_only WHERE source_id=? AND dest_id=?", (sid, did))
                        self.db.conn.execute("""INSERT INTO remote_only SELECT ?,?,i.rel_path,i.size FROM inventory i
                          WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=i.rel_path)""", (sid, did, source["name"]))
                        self.db.conn.execute("UPDATE source_dest SET adopted_at=? WHERE source_id=? AND dest_id=?", (time.time(), sid, did))
                    if mode == "cloud-sync":
                        pair.update(self._cloud_sync_counts(source))
                    self.change_guard.initialize_from_adopt(source)
                except ScannerError as exc:
                    pair["failed"] += 1
                    pair["errors"].append(str(exc))
                    report["failed"] += 1
                    result["exit_code"] = 1
        return result

    def _cloud_sync_counts(self, source):
        """Explain why Cloud Sync entries were not adopted verbatim."""
        name = source["name"]
        only = self.db.conn.execute("""SELECT count(*) FROM cs_inventory c
          WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=c.rel_path)""",
                                   (name,)).fetchone()[0]
        changed = self.db.conn.execute("""SELECT count(*) FROM cs_inventory c
          JOIN observed o ON o.source=? AND o.rel_path=c.rel_path
          WHERE o.size=c.size AND o.mtime_ns/1000000000<>c.mtime""", (name,)).fetchone()[0]
        resized = self.db.conn.execute("""SELECT count(*) FROM cs_inventory c
          JOIN observed o ON o.source=? AND o.rel_path=c.rel_path WHERE o.size<>c.size""",
                                       (name,)).fetchone()[0]
        return {"remote_only": only, "db_only": only,
                "db_mtime_changed": changed, "db_size_changed": resized}

    def recover(self):
        """Replay durable per-file copy evidence, never infer success from size alone."""
        recovered = 0
        rows = self.db.conn.execute("""SELECT b.*,s.name AS source_name,d.name AS dest_name
          FROM batch b JOIN source s ON s.id=b.source_id JOIN destination d ON d.id=b.dest_id
          WHERE b.status='running'""").fetchall()
        for batch in rows:
            copied, _ = read_log(batch["log_path"])
            source = self.sources.get(batch["source_name"])
            dest = next((d for d in self.config["destinations"] if d["name"] == batch["dest_name"]), None)
            mapping = next((m for m in dest["maps"] if m["source"] == batch["source_name"]), None) if dest else None
            eligible = source and mapping and fingerprint(self.config, source, dest, mapping) == batch["fingerprint"]
            with self.db.conn:
                for item in self.db.conn.execute("SELECT * FROM batch_item WHERE batch_id=?", (batch["id"],)).fetchall():
                    good = False
                    if eligible and item["rel_path"] in copied:
                        try:
                            good = unchanged(safe_stat(source["root"], item["rel_path"]), item)
                        except ScannerError:
                            pass
                    if good:
                        self.db.mark_ok(item["file_id"], batch["dest_id"], batch["fingerprint"], item["size"], item["mtime_ns"])
                        recovered += 1
                    else:
                        self.db.conn.execute("UPDATE upload SET status='error',last_error='上次上传被中断，未获得可重放的成功记录' WHERE file_id=? AND dest_id=? AND fingerprint=?",
                                             (item["file_id"], batch["dest_id"], batch["fingerprint"]))
                self.db.conn.execute("UPDATE batch SET status='recovered' WHERE id=?", (batch["id"],))
        return recovered

    def _begin_batch(self, run_id, source, dest, sig, files, log_path):
        sid, did = self.db.ids(source["name"], dest["name"])
        with self.db.conn:
            cur = self.db.conn.execute("INSERT INTO batch(run_id,source_id,dest_id,fingerprint,log_path,started_at) VALUES(?,?,?,?,?,?)",
                                       (run_id, sid, did, sig, log_path, time.time()))
            batch_id = cur.lastrowid
            for row in files:
                self.db.conn.execute("INSERT INTO batch_item VALUES(?,?,?,?,?,?)",
                                     (batch_id, row["file_id"], row["rel_path"], row["size"], row["mtime_ns"], row["inode"]))
                self.db.conn.execute("""INSERT INTO upload(file_id,dest_id,fingerprint,size,mtime_ns,status,attempts)
                  VALUES(?,?,?,?,?,'pending',1) ON CONFLICT(file_id,dest_id) DO UPDATE SET
                  fingerprint=excluded.fingerprint,size=excluded.size,mtime_ns=excluded.mtime_ns,status='pending',
                  attempts=upload.attempts+1,last_error=NULL""", (row["file_id"], did, sig, row["size"], row["mtime_ns"]))
                self.retry.begin(row, did, sig)
        return batch_id, did

    def run(self, destinations, run_id, started, max_transfer=None, max_duration=None):
        # Destination selection happened at command start. A long scan must not
        # give yesterday's selected destination a fresh window after midnight.
        started_wall = self.clock.time() - (self.clock.monotonic() - started)
        day_deadline = started + remaining_day(self.config, started_wall)
        self.artifacts.progress("scanning")
        recovered = self.recover()
        result = self.plan(destinations)
        result["recovered"] = recovered
        if result["change_guard"]["blocked"]:
            self.change_guard.latch(result["change_guard"])
            for report in result["destinations"].values():
                report.update({"planned_bytes": report["bytes"], "bytes": 0, "uploaded": 0,
                               "failed": 0, "deferred": report["planned"], "paused": True})
            return result
        self.db.persist_observation(selected_sources(self.config, destinations))
        general = self.config["general"]
        upload_order = general.get("upload_order", "path")
        byte_limit = parse_size(max_transfer if max_transfer is not None else general["max_transfer"])
        seconds_limit = parse_duration(max_duration if max_duration is not None else general["max_duration"])
        spent = 0
        batch_serial = 0
        budget_hit = False
        had_failure = result["exit_code"] != 0
        max_file = parse_size(general["max_file_size"]) if general.get("max_file_size") else None
        for report in result["destinations"].values():
            report.update({"planned_bytes": report["bytes"], "bytes": 0, "uploaded": 0, "failed": 0,
                           "deferred": report["planned"], "errors": [], "budget_exhausted": False, "retry_batches": 0})
        for dest in destinations:
            report = result["destinations"][dest["name"]]
            dest_spent = 0
            dest_start = self.clock.monotonic()
            dest_limit = parse_size(dest["max_transfer"]) if "max_transfer" in dest else byte_limit
            dest_seconds = parse_duration(dest["max_duration"]) if "max_duration" in dest else seconds_limit
            attempted, failed, excluded = set(), set(), set()
            abort_destination = False

            def remaining():
                current = self.clock.monotonic()
                return min(seconds_limit - (current - started), dest_seconds - (current - dest_start), day_deadline - current)

            while True:
                gate = self.retry.destination_state(dest)
                stop_destination = gate["state"] != "ready"
                for mapping in dest["maps"]:
                    if stop_destination:
                        break
                    source = self.sources[mapping["source"]]
                    sig = fingerprint(self.config, source, dest, mapping)
                    if not self.db.gate(self.config, source, dest, mapping):
                        had_failure = True
                        report["blocked"] = True
                        message = "%s 必须先通过 parity 和 adopt" % source["name"]
                        if message not in report["errors"]:
                            report["errors"].append(message)
                        continue
                    after = None
                    while True:
                        rows = list(self.db.candidates(source, dest, sig, after, general["batch_size"],
                                                       order=upload_order, blacklist=self._blacklist()))
                        if not rows:
                            break
                        last = rows[-1]
                        after = (last["size"], last["rel_path"]) if upload_order == "size_desc" else last["rel_path"]
                        available = min(byte_limit - spent, dest_limit - dest_spent)
                        duration = remaining()
                        if available <= 0 or duration <= 0:
                            budget_hit = report["budget_exhausted"] = True
                            stop_destination = True
                            break
                        files, reservation = [], 0
                        for row in rows:
                            key = (source["name"], row["rel_path"])
                            if key in excluded or self.retry.state(row) != "ready":
                                continue
                            if key in attempted and (not self.retry.policy["enabled"] or not row["retry_failures"]):
                                continue
                            if max_file is not None and row["size"] > max_file:
                                failed.add(key)
                                excluded.add(key)
                                continue
                            if row["size"] > available - reservation:
                                budget_hit = report["budget_exhausted"] = True
                                continue
                            try:
                                if not unchanged(safe_stat(source["root"], row["rel_path"]), row):
                                    raise ScannerError("扫描后文件发生变化，留待下次运行", 1)
                                files.append(row)
                                reservation += row["size"]
                            except ScannerError as exc:
                                failed.add(key)
                                excluded.add(key)
                                if len(report["errors"]) < 20:
                                    report["errors"].append("%s: %s" % (row["rel_path"], exc))
                        if not files:
                            continue
                        duration = remaining()
                        if duration <= 0:
                            budget_hit = report["budget_exhausted"] = True
                            stop_destination = True
                            break
                        batch_serial += 1
                        report["retry_batches"] += int(any(row["retry_failures"] for row in files))
                        file_path = self.artifacts.path("%06d.files" % batch_serial)
                        log_path = self.artifacts.path("%06d.rclone.jsonl" % batch_serial)
                        with open(file_path, "w", encoding="utf-8", newline="\n") as stream:
                            for row in files:
                                stream.write(row["rel_path"] + "\n")
                                attempted.add((source["name"], row["rel_path"]))
                            stream.flush()
                            os.fsync(stream.fileno())
                        batch_id, did = self._begin_batch(run_id, source, dest, sig, files, log_path)
                        # rclone counts bytes from failed attempts too; a limit
                        # exactly equal to the batch size turns one transient
                        # error into a spurious whole-destination stop.
                        allowance = min(available, max(1, reservation) + max(1024 * 1024, reservation // 100))
                        self.artifacts.progress("uploading", destination=dest["name"], source=source["name"],
                                                batch=batch_serial, log_file=os.path.basename(log_path),
                                                planned=report["planned"], uploaded=report["uploaded"],
                                                bytes=report["bytes"], next_retry_at=None)
                        try:
                            transfer = self.transport.copy(source, dest, mapping, file_path, log_path, allowance, duration)
                            actual_bytes = transfer.bytes_transferred
                            if actual_bytes is None:
                                actual_bytes = allowance
                                result["warnings"].append("rclone 未报告字节计数，保守扣除本批硬上限额度")
                            spent += actual_bytes
                            dest_spent += actual_bytes
                            report["bytes"] += actual_bytes
                            if transfer.budget_exhausted:
                                budget_hit = report["budget_exhausted"] = True
                            shared_failure = transfer.failure
                            provider_failures = []
                            with self.db.conn:
                                for row in files:
                                    key = (source["name"], row["rel_path"])
                                    error = None
                                    local_changed = True
                                    try:
                                        if not unchanged(safe_stat(source["root"], row["rel_path"]), row):
                                            raise ScannerError("上传期间本地文件发生变化", 1)
                                        local_changed = False
                                        if row["rel_path"] not in transfer.copied:
                                            raise ScannerError(transfer.error or "没有该文件的 Copied 成功记录", 1)
                                        self.db.mark_ok(row["file_id"], did, sig, row["size"], row["mtime_ns"])
                                        report["uploaded"] += 1
                                        failed.discard(key)
                                    except ScannerError as exc:
                                        error = str(exc)
                                    if error:
                                        # Files merely cut off by the budget
                                        # are still pending, not failures; the
                                        # next run retries them normally.
                                        status = "pending" if transfer.budget_exhausted and not local_changed else "error"
                                        self.db.conn.execute("UPDATE upload SET status=?,last_error=? WHERE file_id=? AND dest_id=?", (status, error, row["file_id"], did))
                                        if transfer.budget_exhausted or local_changed:
                                            self.retry.release_attempt(row, did)
                                            excluded.add(key)
                                        else:
                                            diagnostic = transfer.failures.get(row["rel_path"]) or shared_failure or classify_error(transfer.error or "")
                                            self.retry.failed(row, did, sig, diagnostic)
                                            provider_failures.append(diagnostic)
                                        if not transfer.budget_exhausted:
                                            failed.add(key)
                                        if len(report["errors"]) < 20:
                                            report["errors"].append("%s: %s" % (row["rel_path"], error))
                                if not transfer.budget_exhausted:
                                    # Low-level retries may log an error before
                                    # eventually copying every requested file.
                                    if all(row["rel_path"] in transfer.copied for row in files):
                                        shared_failure = None
                                    if not shared_failure and provider_failures and not transfer.copied and any(d["kind"] != "permanent" for d in provider_failures):
                                        shared_failure = dict(next(d for d in provider_failures if d["kind"] != "permanent"), scope="destination")
                                    if shared_failure:
                                        self.retry.destination_failed(dest, shared_failure)
                                        stop_destination = self.retry.policy["enabled"]
                                    elif transfer.copied:
                                        self.retry.destination_succeeded(dest)
                                self.db.conn.execute("UPDATE batch SET status='finished' WHERE id=?", (batch_id,))
                            if transfer.returncode and not transfer.budget_exhausted and not provider_failures:
                                had_failure = True
                            if transfer.budget_exhausted or stop_destination:
                                break
                        except ScannerError as exc:
                            had_failure = True
                            failed.update((source["name"], row["rel_path"]) for row in files)
                            report["errors"].append(str(exc))
                            # The pre-start reservation bounds retries after recovery.
                            spent += allowance
                            dest_spent += allowance
                            report["bytes"] += allowance
                            stop_destination = True
                            abort_destination = True
                            break
                summary = self._retry_summary(dest, excluded=excluded)
                report.update(summary)
                retry_at = summary["next_retry_at"]
                if (abort_destination or not self.retry.policy["enabled"] or not self.retry.policy["wait_in_run"]
                        or report["budget_exhausted"] or report["blocked"] or retry_at is None):
                    break
                delay = max(0, retry_at - self.clock.time())
                if delay >= remaining():
                    budget_hit = report["budget_exhausted"] = True
                    break
                self.artifacts.progress("waiting", destination=dest["name"], next_retry_at=retry_at,
                                        uploaded=report["uploaded"], bytes=report["bytes"],
                                        retry_waiting=summary["retry_waiting"], retry_stopped=summary["retry_stopped"])
                # Use short waits so signals interrupt promptly. Monotonic time
                # bounds waits even when the wall clock is adjusted.
                wait_until = self.clock.monotonic() + delay
                while self.clock.monotonic() < wait_until:
                    self.clock.sleep(min(1, wait_until - self.clock.monotonic()))
                if remaining() <= 0:
                    budget_hit = report["budget_exhausted"] = True
                    break
                self.artifacts.progress("scanning", next_retry_at=None)
                stats = self.observe(destinations)
                guard = self.change_guard.evaluate(stats)
                result["sources"] = stats
                for source_stats in stats.values():
                    had_failure |= bool(source_stats["errors"])
                    for warning in source_stats["warnings"]:
                        if warning not in result["warnings"] and len(result["warnings"]) < 100:
                            result["warnings"].append(warning)
                result["change_guard"] = guard
                if guard["blocked"]:
                    self.change_guard.latch(guard)
                    for entry in result["destinations"].values():
                        entry["paused"] = True
                    result["exit_code"] = 5
                    report["failed"] = len(failed)
                    report["deferred"] = max(0, report["planned"] - report["uploaded"] - report["failed"])
                    return result
                self.db.persist_observation(selected_sources(self.config, destinations))
            report["failed"] = max(len(failed), summary["retry_stopped"])
            if report["blocked"]:
                report["failed"] = max(report["failed"], report["planned"] - report["uploaded"])
            report["remaining"] = summary["ready"] + summary["retry_waiting"] + summary["retry_stopped"]
            report["deferred"] = max(0, report["remaining"] - report["failed"])
            had_failure |= bool(report["failed"] or report["remaining"])
        result["exit_code"] = 8 if budget_hit else (1 if had_failure else 0)
        if result["exit_code"] == 0:
            self.change_guard.accept_success(selected_sources(self.config, destinations))
            result["change_guard"]["approval_token"] = None
        return result

    def approve_changes(self, token):
        stats = self.db.observe(self.config["sources"])
        report = self.change_guard.approve(stats, token)
        return {"sources": stats, "change_guard": report, "exit_code": 0,
                "note": "已更新异常检查的元数据基准并解除暂停；没有上传文件或修改任何目的地的备份记录"}

    def verify(self, destinations, sample, downloads):
        result = {"destinations": {}, "exit_code": 0}
        for dest in destinations:
            report = {"checked": 0, "passed": 0, "failed": 0, "downloaded": 0, "errors": []}
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                sid, did = self.db.ids(source["name"], dest["name"])
                sig = fingerprint(self.config, source, dest, mapping)
                rows = self.db.conn.execute("""SELECT f.rel_path,u.size,u.mtime_ns,f.inode FROM upload u JOIN file f ON f.id=u.file_id
                  WHERE f.source_id=? AND f.present=1 AND u.dest_id=? AND u.fingerprint=? AND u.status='ok'
                  ORDER BY random() LIMIT ?""", (sid, did, sig, sample)).fetchall()
                if not rows:
                    report["failed"] += 1
                    report["errors"].append("%s 没有可校验的已上传记录" % source["name"])
                for row in rows:
                    report["checked"] += 1
                    try:
                        remote = self.transport.stat(dest, mapping, row["rel_path"])
                        if remote is None or remote.get("IsDir", False) or remote.get("Size") != row["size"]:
                            raise ScannerError("远端不存在或 size 不符", 1)
                        if report["downloaded"] < downloads:
                            before = safe_stat(source["root"], row["rel_path"])
                            if not unchanged(before, row):
                                raise ScannerError("本地文件已变化，不能用它校验旧备份", 1)
                            target = self.artifacts.path("verify-download.tmp")
                            try:
                                self.transport.download(dest, mapping, row["rel_path"], target)
                                local_hash = self._hash(source["root"], row["rel_path"])
                                remote_hash = self._hash(os.path.dirname(target), os.path.basename(target))
                                if local_hash != remote_hash or not unchanged(safe_stat(source["root"], row["rel_path"]), row):
                                    raise ScannerError("下载文件 SHA-256 不符或校验期间本地发生变化", 1)
                                report["downloaded"] += 1
                            finally:
                                if os.path.exists(target):
                                    os.unlink(target)
                        report["passed"] += 1
                    except ScannerError as exc:
                        report["failed"] += 1
                        if len(report["errors"]) < 20:
                            report["errors"].append("%s: %s" % (row["rel_path"], exc))
            result["destinations"][dest["name"]] = report
            if report["failed"]:
                result["exit_code"] = 1
        return result

    @staticmethod
    def _hash(root, rel_path):
        digest = hashlib.sha256()
        with safe_open(root, rel_path) as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.digest()

    def status(self, destinations):
        result = {"destinations": {}, "exit_code": 0, "change_guard": self.change_guard.status()}
        last = self.db.conn.execute("SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()
        result["last_run"] = dict(last) if last else None
        for dest in destinations:
            gate = self.retry.destination_state(dest)
            report = {"ok": 0, "pending": 0, "failed": 0, "missing": 0, "remote_only": 0, "blocked": False,
                      "ready": 0, "retry_waiting": 0, "retry_stopped": 0, "retry_files": [],
                      "retry_destination": gate, "next_retry_at": None}
            for mapping in dest["maps"]:
                source = self.sources[mapping["source"]]
                sid, did = self.db.ids(source["name"], dest["name"])
                sig = fingerprint(self.config, source, dest, mapping)
                report["blocked"] |= not self.db.gate(self.config, source, dest, mapping)
                retry_columns = "0 AS retry_failures,0 AS retry_at,0 AS retry_stopped,NULL AS retry_reason"
                retry_join = ""
                if self.db.schema_version >= 3:
                    retry_columns = "COALESCE(r.failures,0) AS retry_failures,COALESCE(r.next_retry_at,0) AS retry_at,COALESCE(r.stopped,0) AS retry_stopped,r.reason AS retry_reason"
                    retry_join = "LEFT JOIN retry_file r ON r.file_id=f.id AND r.dest_id=u.dest_id AND r.fingerprint=u.fingerprint AND r.size=f.size AND r.mtime_ns=f.mtime_ns"
                # Aggregate ok/missing/pending in SQL. The per-row Python loop
                # cost several seconds on a ~150k-file source, which exceeded
                # the web page's statistics budget and left it permanently
                # unreadable. Only pending rows need per-row retry bookkeeping.
                ok_test = ("f.present=1 AND u.status IN ('ok','missing') AND u.uploaded_at IS NOT NULL"
                           " AND f.size=u.size AND f.mtime_ns=u.mtime_ns")
                blacklist_sql, blacklist_values = self._blacklist_sql("f.rel_path")
                counts = self.db.conn.execute(
                    "SELECT COUNT(*) AS total,"
                    " COALESCE(SUM(CASE WHEN f.present=0 THEN 1 ELSE 0 END),0) AS missing,"
                    " COALESCE(SUM(CASE WHEN COALESCE((" + ok_test + "),0)=1 THEN 1 ELSE 0 END),0) AS ok_count,"
                    " COALESCE(SUM(CASE WHEN f.present=1 AND COALESCE((" + ok_test + "),0)=0"
                    " AND u.status='error' THEN 1 ELSE 0 END),0) AS failed"
                    " FROM file f LEFT JOIN upload u ON u.file_id=f.id AND u.dest_id=? AND u.fingerprint=?"
                    " WHERE f.source_id=?" + blacklist_sql, (did, sig, sid) + blacklist_values).fetchone()
                report["missing"] += counts["missing"]
                report["ok"] += counts["ok_count"]
                report["pending"] += counts["total"] - counts["missing"] - counts["ok_count"]
                report["failed"] += counts["failed"]
                rows = self.db.conn.execute("""SELECT f.rel_path,u.status,
                  """ + retry_columns + """ FROM file f LEFT JOIN upload u ON u.file_id=f.id AND u.dest_id=? AND u.fingerprint=?
                  """ + retry_join + " WHERE f.source_id=? AND f.present=1 AND COALESCE((" + ok_test + "),0)=0"
                  + blacklist_sql,
                  (did, sig, sid) + blacklist_values)
                for row in rows:
                    state = self.retry.state(row, gate)
                    report[{"ready": "ready", "waiting": "retry_waiting", "stopped": "retry_stopped"}[state]] += 1
                    due = max(row["retry_at"], gate["next_retry_at"] or 0)
                    if state != "stopped" and (row["retry_failures"] or gate["state"] == "waiting"):
                        report["next_retry_at"] = min(report["next_retry_at"], due) if report["next_retry_at"] is not None else due
                    if (row["retry_failures"] or state != "ready") and len(report["retry_files"]) < 20:
                        report["retry_files"].append({"source": source["name"], "path": row["rel_path"], "state": state,
                            "attempts": row["retry_failures"], "next_retry_at": due,
                            "reason": gate["reason"] if gate["state"] != "ready" else row["retry_reason"]})
                report["remote_only"] += self.db.conn.execute("SELECT count(*) FROM remote_only WHERE source_id=? AND dest_id=?", (sid, did)).fetchone()[0]
            result["destinations"][dest["name"]] = report
        result["note"] = "status 显示最近一次扫描的账本；实时差异请用 plan"
        return result
