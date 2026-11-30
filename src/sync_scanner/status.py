"""Read-only ledger status projection used by CLI and dashboard."""

from .identity import fingerprint


def read_status(service, destinations):
    result = {"destinations": {}, "exit_code": 0, "change_guard": service.change_guard.status()}
    last = service.db.last_run()
    result["last_run"] = dict(last) if last else None
    for dest in destinations:
        gate = service.retry.destination_state(dest)
        report = {"ok": 0, "pending": 0, "failed": 0, "missing": 0, "remote_only": 0, "blocked": False,
                  "ready": 0, "retry_waiting": 0, "retry_stopped": 0, "retry_files": [],
                  "retry_destination": gate, "next_retry_at": None}
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            sig = fingerprint(service.config, source, dest, mapping)
            report["blocked"] |= not service.db.gate(service.config, source, dest, mapping, sig)
            counts = service.db.upload_counts(source["name"], dest["name"], sig, service._blacklist())
            report["missing"] += counts["missing"]
            report["ok"] += counts["ok_count"]
            report["pending"] += counts["total"] - counts["missing"] - counts["ok_count"]
            report["failed"] += counts["failed"]
            partial = service.retry.report(
                service.db.pending_retry_rows(source["name"], dest["name"], sig, service._blacklist()),
                gate, source["name"], limit=max(0, 20 - len(report["retry_files"])))
            for key in ("ready", "retry_waiting", "retry_stopped"):
                report[key] += partial[key]
            report["retry_files"].extend(partial["retry_files"])
            if partial["next_retry_at"] is not None:
                report["next_retry_at"] = (partial["next_retry_at"] if report["next_retry_at"] is None
                                           else min(report["next_retry_at"], partial["next_retry_at"]))
            report["remote_only"] += service.db.remote_only_count(source["name"], dest["name"])
        result["destinations"][dest["name"]] = report
    result["note"] = "status 显示最近一次扫描的账本；实时差异请用 plan"
    return result
