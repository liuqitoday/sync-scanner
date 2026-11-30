"""Mapping parity and read-only adoption workflows."""

import time

from . import cloudsync
from .domain import selected_sources, unchanged
from .errors import ConfigError, ScannerError
from .identity import fingerprint
from .paths import is_safe_relative_path
from .scanner import safe_stat


def parity_pair(service, source, dest, mapping, sample, from_inventory=False):
    selection = " AND EXISTS(SELECT 1 FROM inventory i WHERE i.rel_path=observed.rel_path AND i.size=observed.size)" if from_inventory else ""
    rows = service.db.conn.execute("SELECT * FROM observed WHERE source=?" + selection + " ORDER BY random() LIMIT ?",
                                (source["name"], sample)).fetchall()
    report = {"checked": len(rows), "passed": 0, "failed": 0, "errors": []}
    if not rows:
        report["errors"].append("没有可校验的本地文件，不能证明映射正确")
        report["failed"] = 1
    for row in rows:
        try:
            remote = service.transport.stat(dest, mapping, row["rel_path"])
            local = safe_stat(source["root"], row["rel_path"])
            if remote is None or remote.get("IsDir", False) or remote.get("Size") != row["size"] or not unchanged(local, row):
                raise ScannerError("远端不存在、尺寸不匹配或本地文件已变化", 1)
            report["passed"] += 1
        except ScannerError as exc:
            report["failed"] += 1
            if len(report["errors"]) < 20:
                report["errors"].append("%s: %s" % (row["rel_path"], exc))
    report["pass_rate"] = report["passed"] / report["checked"] if report["checked"] else 0
    sid, did = service.db.ids(source["name"], dest["name"])
    with service.db.conn:
        service.db.conn.execute("UPDATE source_dest SET parity_at=? WHERE source_id=? AND dest_id=?",
                             (time.time() if report["failed"] == 0 else None, sid, did))
    return report

def parity(service, destinations, sample):
    stats = service.observe(destinations)
    result = {"sources": stats, "destinations": {}, "exit_code": 0}
    for dest in destinations:
        report = {"sources": {}, "checked": 0, "passed": 0, "failed": 0}
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            pair = parity_pair(service, source, dest, mapping, sample)
            if stats[source["name"]]["errors"]:
                pair["failed"] += stats[source["name"]]["errors"]
                sid, did = service.db.ids(source["name"], dest["name"])
                with service.db.conn:
                    service.db.conn.execute("UPDATE source_dest SET parity_at=NULL WHERE source_id=? AND dest_id=?", (sid, did))
            report["sources"][source["name"]] = pair
            for key in ("checked", "passed", "failed"):
                report[key] += pair[key]
        result["destinations"][dest["name"]] = report
        if report["failed"]:
            result["exit_code"] = 1
    return result

def adopt(service, destinations, mode, sample, cloudsync_dir=None, cloudsync_session=None):
    stats = service.db.observe(selected_sources(service.config, destinations), allow_device_change=True)
    result = {"sources": stats, "destinations": {}, "exit_code": 0}
    # Remote adoption may reuse a matching prior parity approval. Otherwise
    # newly added local files would make the required local_only state
    # impossible to initialize. Assume mode always performs fresh sampling.
    for dest in destinations:
        report = {"sources": {}, "failed": 0}
        result["destinations"][dest["name"]] = report
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            sid, did = service.db.ids(source["name"], dest["name"])
            approval = service.db.conn.execute("SELECT parity_at FROM source_dest WHERE source_id=? AND dest_id=?", (sid, did)).fetchone()
            with service.db.conn:
                service.db.conn.execute("UPDATE source_dest SET adopted_at=NULL WHERE source_id=? AND dest_id=?", (sid, did))
            if mode == "remote" and approval and approval[0]:
                pair = {"checked": 0, "passed": 0, "failed": 0, "errors": [], "parity_reused": True}
            elif mode in ("remote", "cloud-sync"):
                # First adoption validates a sample from the actual
                # intersection after listing, allowing local-only files.
                pair = {"checked": 0, "passed": 0, "failed": 0, "errors": [], "parity_pending": True}
            else:
                pair = parity_pair(service, source, dest, mapping, sample)
            if stats[source["name"]]["errors"]:
                pair["failed"] += stats[source["name"]]["errors"]
                pair["errors"].append("本地扫描不完整，禁止接管")
            report["sources"][source["name"]] = pair
            report["failed"] += pair["failed"]
            if pair["failed"]:
                result["exit_code"] = 1
    service.db.persist_observation(selected_sources(service.config, destinations))
    for dest in destinations:
        report = result["destinations"][dest["name"]]
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            pair = report["sources"][source["name"]]
            if pair["failed"]:
                continue
            sid, did = service.db.ids(source["name"], dest["name"])
            sig = fingerprint(service.config, source, dest, mapping)
            try:
                service.db.conn.executescript("DROP TABLE IF EXISTS temp.inventory; CREATE TEMP TABLE inventory(rel_path TEXT PRIMARY KEY,size INTEGER NOT NULL);")
                if mode == "remote":
                    with service.db.conn:
                        for item in service.transport.list_files(dest, mapping):
                            path, size = item.get("Path"), item.get("Size")
                            if not is_safe_relative_path(path) or isinstance(size, bool) or not isinstance(size, int) or size < 0 or item.get("IsDir", False):
                                raise ScannerError("远端清单含无效路径或尺寸；本次接管未提交", 1)
                            try:
                                service.db.conn.execute("INSERT INTO inventory VALUES(?,?)", (path, size))
                            except Exception as exc:
                                raise ScannerError("远端清单有重复或无效条目；本次接管未提交", 1) from exc
                    if pair.pop("parity_pending", False):
                        validated = parity_pair(service, source, dest, mapping, sample, from_inventory=True)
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
                    with service.db.conn:
                        service.db.conn.execute("DROP TABLE IF EXISTS temp.cs_inventory")
                        service.db.conn.execute("""CREATE TEMP TABLE cs_inventory(
                          rel_path TEXT PRIMARY KEY, size INTEGER NOT NULL,
                          mtime INTEGER NOT NULL)""")
                        skipped = 0

                        def inventory_rows():
                            nonlocal skipped
                            for rel_path, local_mtime, local_size, remote_size in cloudsync.iter_entries(cloudsync_dir, session_id):
                                if not is_safe_relative_path(rel_path):
                                    raise ScannerError("Cloud Sync 索引含无效路径: {!r}".format(rel_path), 1)
                                if local_size != remote_size:
                                    # The last Cloud Sync attempt did not finish.
                                    skipped += 1
                                    continue
                                yield (rel_path, remote_size, local_mtime)

                        service.db.conn.executemany(
                            "INSERT OR IGNORE INTO cs_inventory VALUES(?,?,?)", inventory_rows())
                        # Only an exact local metadata match proves the
                        # current bytes are the ones Cloud Sync uploaded.
                        service.db.conn.execute("""INSERT INTO inventory
                          SELECT c.rel_path,c.size FROM cs_inventory c JOIN observed o
                          ON o.source=? AND o.rel_path=c.rel_path AND o.size=c.size
                          AND o.mtime_ns/1000000000=c.mtime""", (source["name"],))
                    pair["cloud_sync_unfinished"] = skipped
                    if pair.pop("parity_pending", False):
                        # Validate the mapping against files Cloud Sync
                        # claims to have uploaded, not against new files.
                        validated = parity_pair(service, source, dest, mapping, sample, from_inventory=True)
                        pair.update(validated)
                        pair["parity_from_inventory"] = True
                        if pair["failed"]:
                            report["failed"] += pair["failed"]
                            result["exit_code"] = 1
                            continue
                else:
                    with service.db.conn:
                        service.db.conn.execute("INSERT INTO inventory SELECT rel_path,size FROM observed WHERE source=?", (source["name"],))
                # A complete inventory is required before any approval/state is committed.
                with service.db.conn:
                    counts = service.db.conn.execute("""SELECT
                      COALESCE(SUM(CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN i.rel_path IS NULL THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN i.rel_path IS NOT NULL AND i.size!=o.size THEN 1 ELSE 0 END),0)
                      FROM observed o LEFT JOIN inventory i ON i.rel_path=o.rel_path WHERE o.source=?""", (source["name"],)).fetchone()
                    pair.update(dict(zip(("matched", "local_only", "size_mismatch"), counts)))
                    pair["remote_only"] = service.db.conn.execute("SELECT count(*) FROM inventory i WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=i.rel_path)", (source["name"],)).fetchone()[0]
                    if mode == "cloud-sync":
                        # Cloud Sync's index may predate uploads proven by
                        # this tool. Preserve those current-version records;
                        # the index alone cannot revoke durable copy evidence.
                        service.db.conn.execute("""DELETE FROM upload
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
                        service.db.conn.execute("""DELETE FROM upload WHERE dest_id=?
                          AND file_id IN (SELECT id FROM file WHERE source_id=?)""", (did, sid))
                    service.db.conn.execute("""INSERT OR IGNORE INTO upload(file_id,dest_id,fingerprint,size,mtime_ns,uploaded_at,status)
                      SELECT f.id,?,?,o.size,o.mtime_ns,
                        CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN ? ELSE NULL END,
                        CASE WHEN i.rel_path IS NOT NULL AND i.size=o.size THEN 'ok' ELSE 'pending' END
                      FROM observed o JOIN file f ON f.source_id=? AND f.rel_path=o.rel_path
                      LEFT JOIN inventory i ON i.rel_path=o.rel_path WHERE o.source=?""",
                                         (did, sig, time.time(), sid, source["name"]))
                    service.db.conn.execute("DELETE FROM remote_only WHERE source_id=? AND dest_id=?", (sid, did))
                    service.db.conn.execute("""INSERT INTO remote_only SELECT ?,?,i.rel_path,i.size FROM inventory i
                      WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=i.rel_path)""", (sid, did, source["name"]))
                    service.db.conn.execute("UPDATE source_dest SET adopted_at=? WHERE source_id=? AND dest_id=?", (time.time(), sid, did))
                if mode == "cloud-sync":
                    pair.update(cloud_sync_counts(service, source))
                service.change_guard.initialize_from_adopt(source)
            except ScannerError as exc:
                pair["failed"] += 1
                pair["errors"].append(str(exc))
                report["failed"] += 1
                result["exit_code"] = 1
    return result

def cloud_sync_counts(service, source):
    """Explain why Cloud Sync entries were not adopted verbatim."""
    name = source["name"]
    only = service.db.conn.execute("""SELECT count(*) FROM cs_inventory c
      WHERE NOT EXISTS(SELECT 1 FROM observed o WHERE o.source=? AND o.rel_path=c.rel_path)""",
                               (name,)).fetchone()[0]
    changed = service.db.conn.execute("""SELECT count(*) FROM cs_inventory c
      JOIN observed o ON o.source=? AND o.rel_path=c.rel_path
      WHERE o.size=c.size AND o.mtime_ns/1000000000<>c.mtime""", (name,)).fetchone()[0]
    resized = service.db.conn.execute("""SELECT count(*) FROM cs_inventory c
      JOIN observed o ON o.source=? AND o.rel_path=c.rel_path WHERE o.size<>c.size""",
                                   (name,)).fetchone()[0]
    return {"remote_only": only, "db_only": only,
            "db_mtime_changed": changed, "db_size_changed": resized}
