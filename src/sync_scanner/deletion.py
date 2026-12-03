"""Remote deletion for destinations explicitly configured to mirror local deletes.

Deletion is deliberately narrow: only files with durable upload/adopt evidence
for the exact source-to-destination mapping and version are considered. The
current scan must prove the file absent, and an unreadable subtree always wins
over a deletion. No remote tree is enumerated to discover other files.
"""

import os
import re

from .errors import ScannerError
from .identity import fingerprint
from .scanner import stat_if_exists


def enabled(destination):
    return destination.get("missing_policy") == "delete"


def preview(service, destination, source, signature, limit=0):
    """Read-only count and optional sample used by plan and warnings."""
    if not enabled(destination):
        return 0, []
    count = service.db.deletable_count(source, destination, signature, service.blacklist)
    rows = service.db.deletion_candidates(source, destination, signature,
                                          limit=limit, blacklist=service.blacklist)
    return count, [{"source": source["name"], "path": row["rel_path"], "size": row["size"]}
                   for row in rows]


def _verified_absent(source, rows, report):
    """Re-check locally immediately before an irreversible remote delete."""
    confirmed, skipped = [], 0
    for row in rows:
        try:
            info = stat_if_exists(source["root"], row["rel_path"])
        except ScannerError as exc:
            skipped += 1
            if len(report.setdefault("errors", [])) < 20:
                report["errors"].append("删除前本地复核失败，已跳过 %s: %s" % (row["rel_path"], exc))
            continue
        if info is None:
            confirmed.append(row)
        else:
            skipped += 1
    return confirmed, skipped


def _write_list(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(row["rel_path"] + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def run_destination(service, destination, budget, report):
    """Delete matching remote files after uploads for one destination.

    Returns ``{"budget_exhausted": bool}`` so the caller can propagate exit 8.
    """
    if not enabled(destination):
        return {"budget_exhausted": False}
    # Config validation already enforces this; repeat the invariant here so a
    # programmatic caller cannot delete without the anomaly guard.
    if not service.change_guard.policy["enabled"]:
        raise ScannerError("missing_policy=delete 必须启用 change_guard.enabled")
    gate = service.retry.destination_state(destination)
    if gate["state"] != "ready":
        return {"budget_exhausted": False}
    if service.transport is None:
        raise ScannerError("missing_policy=delete 需要可用的 rclone 传输")
    report.setdefault("deleted", 0)
    report.setdefault("delete_failed", 0)
    report.setdefault("delete_deferred", 0)
    report.setdefault("delete_skipped", 0)
    batch_size = service.config["general"]["batch_size"]
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", destination["name"])
    serial = 0
    for mapping in destination["maps"]:
        source = service.sources[mapping["source"]]
        signature = fingerprint(service.config, source, destination, mapping)
        if not service.db.gate(service.config, source, destination, mapping, signature):
            continue
        after = None
        while True:
            rows = list(service.db.deletion_candidates(
                source, destination, signature, batch_size,
                blacklist=service.blacklist, after=after))
            if not rows:
                break
            last_path = rows[-1]["rel_path"]
            if budget.remaining() <= 0:
                report["budget_exhausted"] = True
                report["delete_deferred"] += len(rows)
                return {"budget_exhausted": True}
            rows, skipped = _verified_absent(source, rows, report)
            report["delete_skipped"] += skipped
            if skipped and len(report["errors"]) < 20:
                report["errors"].append("%s: %d 个文件在删除前重新出现或无法安全确认，已跳过"
                                        % (destination["name"], skipped))
            if not rows:
                # Advance past locally present paths; the next scan will
                # reconcile their ledger state without blocking later paths.
                after = last_path
                continue
            duration = budget.remaining()
            if duration <= 0:
                report["budget_exhausted"] = True
                report["delete_deferred"] += len(rows)
                return {"budget_exhausted": True}
            serial += 1
            files_path = service.artifacts.path("delete-%s-%06d.files" % (safe_name, serial))
            log_path = service.artifacts.path("delete-%s-%06d.rclone.jsonl" % (safe_name, serial))
            _write_list(files_path, rows)
            service.artifacts.progress("deleting", destination=destination["name"],
                                       source=source["name"], files=len(rows),
                                       deleted=report["deleted"], delete_deferred=report["delete_deferred"])
            try:
                result = service.transport.delete(destination, mapping, files_path, log_path, duration)
            except ScannerError as exc:
                _, did = service.db.ids(source["name"], destination["name"])
                with service.db.conn:
                    for row in rows:
                        service.db.mark_delete_error(row["file_id"], did, str(exc))
                report["delete_failed"] += len(rows)
                if len(report["errors"]) < 20:
                    report["errors"].append("%s: %s" % (destination["name"], exc))
                return {"budget_exhausted": False}
            complete = result.returncode == 0 and not result.budget_exhausted
            _, did = service.db.ids(source["name"], destination["name"])
            failures = getattr(result, "failures", {}) or {}
            marked = state_changed = failed_here = 0
            file_scoped_failures = 0
            with service.db.conn:
                for row in rows:
                    if complete or row["rel_path"] in result.deleted:
                        if service.db.mark_deleted(row["file_id"], did):
                            report["deleted"] += 1
                            marked += 1
                        else:
                            report["delete_deferred"] += 1
                            state_changed += 1
                    elif result.budget_exhausted:
                        pass
                    else:
                        diagnostic = failures.get(row["rel_path"])
                        reason = (diagnostic or {}).get("reason") or result.error or "rclone 未确认删除"
                        service.db.mark_delete_error(row["file_id"], did, reason)
                        report["delete_failed"] += 1
                        failed_here += 1
                        if diagnostic and diagnostic.get("scope") == "file":
                            file_scoped_failures += 1
                        if len(report["errors"]) < 20:
                            report["errors"].append("删除 %s/%s 失败: %s"
                                                    % (source["name"], row["rel_path"], reason))
            if complete or (failed_here == 0 and marked + state_changed == len(rows)):
                after = last_path
                continue
            if result.budget_exhausted:
                report["budget_exhausted"] = True
                report["delete_deferred"] += len(rows) - marked - state_changed - failed_here
                return {"budget_exhausted": True}
            shared = getattr(result, "failure", None)
            if shared and service.retry.policy["enabled"]:
                service.retry.destination_failed(destination, shared)
            if shared:
                return {"budget_exhausted": False}
            if failed_here and file_scoped_failures != failed_here and marked + state_changed == 0:
                # A failure without a file-scoped diagnostic may be
                # destination-wide; do not keep hammering unknown paths.
                return {"budget_exhausted": False}
            after = last_path
    return {"budget_exhausted": False}
