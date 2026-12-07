"""Upload execution, recovery and batch persistence workflows."""

import os
import time

from . import deletion
from .config import parse_size
from .diagnostics import classify_error
from .domain import selected_sources, unchanged
from .errors import ScannerError
from .identity import fingerprint
from .planning import build_plan, retry_summary
from .run_budget import RunBudget
from .rclone import read_log
from .rotation import remaining_day
from .scanner import safe_stat


def recover(service):
    """Replay durable per-file copy evidence, never infer success from size alone."""
    recovered = 0
    rows = service.db.conn.execute("""SELECT b.*,s.name AS source_name,d.name AS dest_name
      FROM batch b JOIN source s ON s.id=b.source_id JOIN destination d ON d.id=b.dest_id
      WHERE b.status='running'""").fetchall()
    for batch in rows:
        copied, _ = read_log(batch["log_path"])
        source = service.sources.get(batch["source_name"])
        dest = next((d for d in service.config["destinations"] if d["name"] == batch["dest_name"]), None)
        mapping = next((m for m in dest["maps"] if m["source"] == batch["source_name"]), None) if dest else None
        eligible = source and mapping and fingerprint(service.config, source, dest, mapping) == batch["fingerprint"]
        with service.db.conn:
            for item in service.db.conn.execute("SELECT * FROM batch_item WHERE batch_id=?", (batch["id"],)).fetchall():
                good = False
                if eligible and item["rel_path"] in copied:
                    try:
                        good = unchanged(safe_stat(source["root"], item["rel_path"]), item)
                    except ScannerError:
                        pass
                if good:
                    service.db.mark_ok(item["file_id"], batch["dest_id"], batch["fingerprint"], item["size"], item["mtime_ns"])
                    recovered += 1
                else:
                    service.db.conn.execute("UPDATE upload SET status='error',last_error='上次上传被中断，未获得可重放的成功记录' WHERE file_id=? AND dest_id=? AND fingerprint=?",
                                         (item["file_id"], batch["dest_id"], batch["fingerprint"]))
            service.db.conn.execute("UPDATE batch SET status='recovered' WHERE id=?", (batch["id"],))
    return recovered

def begin_batch(service, run_id, source, dest, sig, files, log_path):
    sid, did = service.db.ids(source["name"], dest["name"])
    with service.db.conn:
        cur = service.db.conn.execute("INSERT INTO batch(run_id,source_id,dest_id,fingerprint,log_path,started_at) VALUES(?,?,?,?,?,?)",
                                   (run_id, sid, did, sig, log_path, time.time()))
        batch_id = cur.lastrowid
        for row in files:
            service.db.conn.execute("INSERT INTO batch_item VALUES(?,?,?,?,?,?)",
                                 (batch_id, row["file_id"], row["rel_path"], row["size"], row["mtime_ns"], row["inode"]))
            service.db.conn.execute("""INSERT INTO upload(file_id,dest_id,fingerprint,size,mtime_ns,status,attempts)
              VALUES(?,?,?,?,?,'pending',1) ON CONFLICT(file_id,dest_id) DO UPDATE SET
              fingerprint=excluded.fingerprint,size=excluded.size,mtime_ns=excluded.mtime_ns,status='pending',
              attempts=upload.attempts+1,last_error=NULL""", (row["file_id"], did, sig, row["size"], row["mtime_ns"]))
            service.retry.begin(row, did, sig)
    return batch_id, did

def run(service, destinations, run_id, started, max_transfer=None, max_duration=None):
    # Destination selection happened at command start. A long scan must not
    # give yesterday's selected destination a fresh window after midnight.
    started_wall = service.clock.time() - (service.clock.monotonic() - started)
    day_deadline = started + remaining_day(service.config, started_wall)
    service.artifacts.progress("scanning")
    recovered = recover(service)
    result = build_plan(service, destinations)
    result["recovered"] = recovered
    if result["change_guard"]["blocked"]:
        service.change_guard.latch(result["change_guard"])
        for report in result["destinations"].values():
            report.update({"planned_bytes": report["bytes"], "bytes": 0, "uploaded": 0,
                           "failed": 0, "deferred": report["planned"], "paused": True})
        return result
    service.db.persist_observation(selected_sources(service.config, destinations))
    general = service.config["general"]
    upload_order = general.get("upload_order", "path")
    budget = RunBudget(general, max_transfer, max_duration, started, day_deadline, service.clock)
    batch_serial = 0
    budget_hit = False
    had_failure = result["exit_code"] != 0
    max_file = parse_size(general["max_file_size"]) if general.get("max_file_size") else None
    for report in result["destinations"].values():
        report.update({"planned_bytes": report["bytes"], "bytes": 0, "uploaded": 0, "failed": 0,
                       "deferred": report["planned"], "errors": [], "budget_exhausted": False, "retry_batches": 0,
                       "deleted": 0, "delete_failed": 0, "delete_deferred": 0, "delete_skipped": 0})
    for dest in destinations:
        report = result["destinations"][dest["name"]]
        budget.start_destination(dest)
        attempted, failed, excluded = set(), set(), set()
        abort_destination = False

        while True:
            gate = service.retry.destination_state(dest)
            stop_destination = gate["state"] != "ready"
            for mapping in dest["maps"]:
                if stop_destination:
                    break
                source = service.sources[mapping["source"]]
                sig = fingerprint(service.config, source, dest, mapping)
                if not service.db.gate(service.config, source, dest, mapping, sig):
                    had_failure = True
                    report["blocked"] = True
                    message = "%s 必须先通过 parity 和 adopt" % source["name"]
                    if message not in report["errors"]:
                        report["errors"].append(message)
                    continue
                after = None
                while True:
                    rows = list(service.db.candidates(source, dest, sig, after, general["batch_size"],
                                                   order=upload_order, blacklist=service.blacklist))
                    if not rows:
                        break
                    last = rows[-1]
                    after = (last["size"], last["rel_path"]) if upload_order == "size_desc" else last["rel_path"]
                    available = budget.available()
                    duration = budget.remaining()
                    if available <= 0 or duration <= 0:
                        budget_hit = report["budget_exhausted"] = True
                        stop_destination = True
                        break
                    files, reservation = [], 0
                    for row in rows:
                        key = (source["name"], row["rel_path"])
                        if key in excluded or service.retry.state(row) != "ready":
                            continue
                        if key in attempted and (not service.retry.policy["enabled"] or not row["retry_failures"]):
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
                    duration = budget.remaining()
                    if duration <= 0:
                        budget_hit = report["budget_exhausted"] = True
                        stop_destination = True
                        break
                    batch_serial += 1
                    report["retry_batches"] += int(any(row["retry_failures"] for row in files))
                    file_path = service.artifacts.path("%06d.files" % batch_serial)
                    log_path = service.artifacts.path("%06d.rclone.jsonl" % batch_serial)
                    with open(file_path, "w", encoding="utf-8", newline="\n") as stream:
                        for row in files:
                            stream.write(row["rel_path"] + "\n")
                            attempted.add((source["name"], row["rel_path"]))
                        stream.flush()
                        os.fsync(stream.fileno())
                    batch_id, did = begin_batch(service, run_id, source, dest, sig, files, log_path)
                    # rclone counts bytes from failed attempts too; a limit
                    # exactly equal to the batch size turns one transient
                    # error into a spurious whole-destination stop.
                    allowance = min(available, max(1, reservation) + max(1024 * 1024, reservation // 100))
                    service.artifacts.progress("uploading", destination=dest["name"], source=source["name"],
                                            batch=batch_serial, log_file=os.path.basename(log_path),
                                            planned=report["planned"], uploaded=report["uploaded"],
                                            bytes=report["bytes"], next_retry_at=None)
                    try:
                        transfer = service.transport.copy(source, dest, mapping, file_path, log_path, allowance, duration)
                        actual_bytes = transfer.bytes_transferred
                        if actual_bytes is None:
                            actual_bytes = allowance
                            result["warnings"].append("rclone 未报告字节计数，保守扣除本批硬上限额度")
                        budget.charge(actual_bytes)
                        report["bytes"] += actual_bytes
                        if transfer.budget_exhausted:
                            budget_hit = report["budget_exhausted"] = True
                        shared_failure = transfer.failure
                        provider_failures = []
                        with service.db.conn:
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
                                    service.db.mark_ok(row["file_id"], did, sig, row["size"], row["mtime_ns"])
                                    report["uploaded"] += 1
                                    failed.discard(key)
                                except ScannerError as exc:
                                    error = str(exc)
                                if error:
                                    # Files merely cut off by the budget
                                    # are still pending, not failures; the
                                    # next run retries them normally.
                                    status = "pending" if transfer.budget_exhausted and not local_changed else "error"
                                    service.db.conn.execute("UPDATE upload SET status=?,last_error=? WHERE file_id=? AND dest_id=?", (status, error, row["file_id"], did))
                                    if transfer.budget_exhausted or local_changed:
                                        service.retry.release_attempt(row, did)
                                        excluded.add(key)
                                    else:
                                        diagnostic = transfer.failures.get(row["rel_path"]) or shared_failure or classify_error(transfer.error or "")
                                        service.retry.failed(row, did, sig, diagnostic)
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
                                    service.retry.destination_failed(dest, shared_failure)
                                    stop_destination = service.retry.policy["enabled"]
                                elif transfer.copied:
                                    service.retry.destination_succeeded(dest)
                            service.db.conn.execute("UPDATE batch SET status='finished' WHERE id=?", (batch_id,))
                        if transfer.returncode and not transfer.budget_exhausted and not provider_failures:
                            had_failure = True
                        if transfer.budget_exhausted or stop_destination:
                            break
                    except ScannerError as exc:
                        had_failure = True
                        failed.update((source["name"], row["rel_path"]) for row in files)
                        report["errors"].append(str(exc))
                        # The pre-start reservation bounds retries after recovery.
                        budget.charge(allowance)
                        report["bytes"] += allowance
                        stop_destination = True
                        abort_destination = True
                        break
            summary = retry_summary(service, dest, excluded=excluded)
            report.update(summary)
            retry_at = summary["next_retry_at"]
            if (abort_destination or not service.retry.policy["enabled"] or not service.retry.policy["wait_in_run"]
                    or report["budget_exhausted"] or report["blocked"] or retry_at is None):
                break
            delay = max(0, retry_at - service.clock.time())
            if delay >= budget.remaining():
                budget_hit = report["budget_exhausted"] = True
                break
            service.artifacts.progress("waiting", destination=dest["name"], next_retry_at=retry_at,
                                    uploaded=report["uploaded"], bytes=report["bytes"],
                                    retry_waiting=summary["retry_waiting"], retry_stopped=summary["retry_stopped"])
            # Use short waits so signals interrupt promptly. Monotonic time
            # bounds waits even when the wall clock is adjusted.
            wait_until = service.clock.monotonic() + delay
            while service.clock.monotonic() < wait_until:
                service.clock.sleep(min(1, wait_until - service.clock.monotonic()))
            if budget.remaining() <= 0:
                budget_hit = report["budget_exhausted"] = True
                break
            service.artifacts.progress("scanning", next_retry_at=None)
            stats = service.observe(destinations)
            guard = service.change_guard.evaluate(stats)
            result["sources"] = stats
            for source_stats in stats.values():
                had_failure |= bool(source_stats["errors"])
                for warning in source_stats["warnings"]:
                    if warning not in result["warnings"] and len(result["warnings"]) < 100:
                        result["warnings"].append(warning)
            result["change_guard"] = guard
            if guard["blocked"]:
                service.change_guard.latch(guard)
                for entry in result["destinations"].values():
                    entry["paused"] = True
                result["exit_code"] = 5
                report["failed"] = len(failed)
                report["deferred"] = max(0, report["planned"] - report["uploaded"] - report["failed"])
                return result
            service.db.persist_observation(selected_sources(service.config, destinations))
        # Merely finishing the upload phase is insufficient: a budget cutoff
        # or a file-specific failure may leave a renamed file unprotected at
        # its new path. Keep the old remote copies until this destination's
        # upload queue is empty, including files excluded for this run.
        report["remaining"] = summary["ready"] + summary["retry_waiting"] + summary["retry_stopped"]
        if not abort_destination and not report["blocked"] and not report["remaining"]:
            removed = deletion.run_destination(service, dest, budget, report)
            budget_hit = budget_hit or removed["budget_exhausted"]
            had_failure = had_failure or bool(report["delete_failed"])
        elif deletion.enabled(dest):
            report["delete_deferred"] = report["deletable"]
            if report["delete_deferred"]:
                result["warnings"].append("%s 的上传尚未完成，已延后 %d 个远端删除，保留旧副本"
                                          % (dest["name"], report["delete_deferred"]))
        report["failed"] = max(len(failed), summary["retry_stopped"])
        if report["blocked"]:
            report["failed"] = max(report["failed"], report["planned"] - report["uploaded"])
        report["deferred"] = max(0, report["remaining"] - report["failed"])
        had_failure |= bool(report["failed"] or report["remaining"])
    result["exit_code"] = 8 if budget_hit else (1 if had_failure else 0)
    if result["exit_code"] == 0:
        service.change_guard.accept_success(selected_sources(service.config, destinations))
        result["change_guard"]["approval_token"] = None
    return result
