"""Read-only plan construction and retry reporting."""

from . import deletion
from .config import parse_size
from .domain import selected_sources
from .identity import fingerprint


def retry_summary(service, dest, limit=20, excluded=()):
    gate = service.retry.destination_state(dest)
    summary = {"ready": 0, "retry_waiting": 0, "retry_stopped": 0,
               "retry_files": [], "next_retry_at": None, "retry_destination": gate}
    for mapping in dest["maps"]:
        source = service.sources[mapping["source"]]
        sig = fingerprint(service.config, source, dest, mapping)
        rows = service.db.candidates(source, dest, sig,
                                     order=service.config["general"].get("upload_order", "path"),
                                     blacklist=service.blacklist)
        partial = service.retry.report(rows, gate, source["name"],
                                       limit=max(0, limit - len(summary["retry_files"])),
                                       excluded=excluded)
        for key in ("ready", "retry_waiting", "retry_stopped"):
            summary[key] += partial[key]
        summary["retry_files"].extend(partial["retry_files"])
        if partial["next_retry_at"] is not None:
            summary["next_retry_at"] = (partial["next_retry_at"] if summary["next_retry_at"] is None
                                        else min(summary["next_retry_at"], partial["next_retry_at"]))
    return summary


def missing_count(service, destinations):
    return sum(service.db.missing_count(source["name"])
               for source in selected_sources(service.config, destinations))


def build_plan(service, destinations, limit=0, observe=True):
    stats = service.observe(destinations) if observe else {}
    result = {"sources": stats, "destinations": {}, "warnings": [], "exit_code": 0}
    result.update(service.db.scan_changes())
    max_file = service.config["general"].get("max_file_size")
    max_file = parse_size(max_file) if max_file else None
    for dest in destinations:
        report = {"planned": 0, "bytes": 0, "retries": 0, "missing": 0, "deletable": 0,
                  "blocked": False, "sources": {}, "files": [], "delete_files": [],
                  "oversized": 0, "large_files": 0}
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            sig = fingerprint(service.config, source, dest, mapping)
            entry = {"planned": 0, "bytes": 0, "retries": 0, "deletable": 0,
                     "ready": service.db.gate(service.config, source, dest, mapping, sig)}
            report["blocked"] = report["blocked"] or not entry["ready"]
            if observe and deletion.enabled(dest):
                count, samples = deletion.preview(service, dest, source, sig,
                                                  max(0, limit - len(report["delete_files"])))
                entry["deletable"] = count
                report["delete_files"].extend(samples)
            for row in service.db.candidates(source, dest, sig,
                                             order=service.config["general"].get("upload_order", "path"),
                                             blacklist=service.blacklist):
                entry["planned"] += 1
                entry["bytes"] += row["size"]
                entry["retries"] += int(row["attempts"] > 0)
                report["oversized"] += int(max_file is not None and row["size"] > max_file)
                report["large_files"] += int(row["size"] >= 1024 ** 3)
                if len(report["files"]) < limit:
                    report["files"].append({"source": source["name"], "path": row["rel_path"],
                                            "size": row["size"], "reason": row["reason"]})
            entry["missing"] = service.db.missing_count(source["name"])
            report["sources"][source["name"]] = entry
            for field in ("planned", "bytes", "retries", "missing", "deletable"):
                report[field] += entry[field]
        result["destinations"][dest["name"]] = report
        if report["blocked"]:
            result["warnings"].append("%s 有映射尚未通过 parity/adopt，run 会阻止此映射上传" % dest["name"])
        if report["oversized"]:
            result["warnings"].append("%s 有 %d 个文件超过 max_file_size，将保持 pending" % (dest["name"], report["oversized"]))
        if report["large_files"]:
            result["warnings"].append("%s 有 %d 个待传文件达到 1 GiB；请核对预算或显式设置 max_file_size" % (dest["name"], report["large_files"]))
        if report["deletable"]:
            result["warnings"].append("%s 有 %d 个已本地删除文件可在本次 run 删除远端副本（missing_policy=delete）"
                                      % (dest["name"], report["deletable"]))
        report.update(retry_summary(service, dest, limit))
    for stats_for_source in stats.values():
        result["warnings"].extend(stats_for_source["warnings"])
        if stats_for_source["errors"]:
            result["exit_code"] = 1
    result["missing_count"] = missing_count(service, destinations)
    result["change_guard"] = service.change_guard.evaluate(stats)
    if result["change_guard"]["blocked"]:
        result["exit_code"] = 5
    return result
