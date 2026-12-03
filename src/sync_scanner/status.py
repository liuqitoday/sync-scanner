"""Read-only ledger status projections used by CLI and dashboard."""

from urllib.parse import urlsplit

from .change_guard import ChangeGuard
from .config import configured_blacklist
from .identity import destination_identity, fingerprint, parse_remotes
from .retry import RetryState


def deletion_mappings(config, destination, credential_text):
    endpoints = parse_remotes(credential_text)
    endpoint = endpoints.get(destination["remote"], {})
    url = urlsplit(endpoint.get("url") or "")
    if (endpoint.get("type") != "webdav" or url.scheme not in ("http", "https") or not url.hostname
            or url.username is not None or url.query or url.fragment):
        raise ValueError("目的地缺少有效的 WebDAV 配置，请在 NAS 上检查连接设置")
    sources = {source["name"]: source for source in config["sources"]}
    return [(sources[mapping["source"]], mapping,
             fingerprint(config, sources[mapping["source"]], destination, mapping, endpoints=endpoints))
            for mapping in destination["maps"]]


def recorded_deletion_preview(config, db, destination, mappings, limit):
    """Return the recorded candidate sample, or an explanation why it cannot be used."""
    if ChangeGuard(config, db).hold() is not None:
        return None, "异常变更保护已暂停任务，请先在 NAS 核对并解除暂停"
    if any(not db.guard_baseline_matches(source["name"], ChangeGuard.identity(source)) for source in config["sources"]):
        return None, "异常变更保护缺少匹配当前源目录规则的可信基准，请先在 NAS 完成接管或批准变更"
    if any(not db.gate(config, source, destination, mapping, identity) for source, mapping, identity in mappings):
        return None, "此目的地的映射尚未通过路径校验或接管，请先在 NAS 核对"
    identity = destination_identity(signature for _, _, signature in mappings)
    if RetryState(config, db).destination_state(destination, identity=identity)["state"] != "ready":
        return None, "此目的地正在等待重试或已停止重试，请先处理重试状态"
    blacklist = configured_blacklist(config)
    count, examples = 0, []
    for source, _, identity in mappings:
        count += db.deletable_count(source, destination, identity, blacklist, recorded=True)
        remaining = limit - len(examples)
        if remaining > 0:
            rows = db.deletion_candidates(source, destination, identity, remaining, blacklist, recorded=True)
            examples.extend({"source": source["name"], "path": row["rel_path"]} for row in rows)
    return {"count": count, "examples": examples}, None


def read_status(config, db, destinations, change_guard=None, retry=None):
    change_guard = change_guard or ChangeGuard(config, db)
    retry = retry or RetryState(config, db)
    blacklist = configured_blacklist(config)
    sources = {source["name"]: source for source in config["sources"]}
    result = {"destinations": {}, "exit_code": 0, "change_guard": change_guard.status()}
    last = db.last_run()
    result["last_run"] = dict(last) if last else None
    for dest in destinations:
        gate = retry.destination_state(dest)
        report = {"ok": 0, "pending": 0, "failed": 0, "missing": 0, "deleted": 0, "deletable": 0,
                  "remote_only": 0, "blocked": False,
                  "ready": 0, "retry_waiting": 0, "retry_stopped": 0, "retry_files": [],
                  "retry_destination": gate, "next_retry_at": None}
        for mapping in dest["maps"]:
            source = sources[mapping["source"]]
            sig = fingerprint(config, source, dest, mapping)
            report["blocked"] |= not db.gate(config, source, dest, mapping, sig)
            counts = db.upload_counts(source["name"], dest["name"], sig, blacklist)
            report["missing"] += counts["missing"]
            report["deleted"] += counts["deleted"]
            if dest.get("missing_policy") == "delete":
                report["deletable"] += counts["deletable"]
            report["ok"] += counts["ok_count"]
            report["pending"] += counts["total"] - counts["missing"] - counts["deleted"] - counts["ok_count"]
            report["failed"] += counts["failed"]
            partial = retry.report(
                db.pending_retry_rows(source["name"], dest["name"], sig, blacklist),
                gate, source["name"], limit=max(0, 20 - len(report["retry_files"])))
            for key in ("ready", "retry_waiting", "retry_stopped"):
                report[key] += partial[key]
            report["retry_files"].extend(partial["retry_files"])
            if partial["next_retry_at"] is not None:
                report["next_retry_at"] = (partial["next_retry_at"] if report["next_retry_at"] is None
                                           else min(report["next_retry_at"], partial["next_retry_at"]))
            report["remote_only"] += db.remote_only_count(source["name"], dest["name"])
        result["destinations"][dest["name"]] = report
    result["note"] = "status 显示最近一次扫描的账本；实时差异请用 plan"
    return result
