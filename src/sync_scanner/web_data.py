"""Bounded, cached dashboard reads; no source scans or remote operations."""

import fcntl
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import tempfile
import time

from .config import configured_blacklist, decode_config, load_config, validate_config
from .db import Manifest
from .errors import ConfigError, LockBusy, ScannerError
from .limits import DESTINATION_LIMIT_KEYS, effective_limits, overridden_limits
from .diagnostics import classify_error
from .outcome import result_outcome
from .rotation import select_for_command
from .runtime import RCLONE_LOG_RE, RUN_DIR_RE, RunLock, atomic_write
from .status import deletion_mappings, read_status, recorded_deletion_preview


EDITABLE = {
    "general": ("bwlimit", "max_transfer", "max_duration", "upload_order", "max_file_size", "log_keep",
                "timeout", "contimeout", "tpslimit", "batch_size", "checkers", "low_level_retries"),
    "rotation": ("enabled", "start_date", "utc_offset", "destinations"),
    "retry": ("enabled", "max_attempts", "initial_delay", "max_delay", "multiplier", "jitter", "wait_in_run"),
    "change_guard": ("enabled", "max_affected_files", "max_affected_ratio", "min_affected_files"),
}


CONFIG_MAX_BYTES = 128 * 1024
WEB_BLACKLIST_LIMIT = 900
DELETION_PREVIEW_TTL = 120
DELETION_PREVIEW_LIMIT = 10
EVENT_PAGE_SIZE = 50
EVENT_LOG_MAX_BYTES = 4 * 1024 * 1024
EVENT_LOG_TAIL_BYTES = 256 * 1024
EVENT_TOTAL_LOG_BYTES = 32 * 1024 * 1024
EVENT_TOTAL_LIMIT = 50000


class WebError(Exception):
    def __init__(self, message, status=400, code=None, field=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field


def read_file(path, limit=1024 * 1024, tail=False):
    """Read a regular file with a hard byte limit, without following its link."""
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise WebError("读取目标不是普通文件")
        if tail:
            offset = max(0, metadata.st_size - limit)
            stream.seek(offset)
            content = stream.read(limit)
            return content.split(b"\n", 1)[-1] if offset else content
        if metadata.st_size > limit:
            raise WebError("文件超过页面读取上限，请在 NAS 上查看")
        return stream.read(limit + 1)


def read_json(path):
    try:
        value = json.loads(read_file(path).decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, WebError, RecursionError):
        return {}


def check_web_path(path, config):
    """New web files must not collide with data, credentials or run artifacts."""
    resolved = os.path.realpath(str(path))
    general = config["general"]
    protected = [os.path.realpath(general[key]) for key in ("db", "lock", "rclone_config")]
    if os.path.isabs(general["rclone"]):
        protected.append(os.path.realpath(general["rclone"]))
    protected.extend(os.path.realpath(general["db"]) + suffix for suffix in (".guard", "-wal", "-shm"))
    roots = [os.path.realpath(s["root"]) for s in config["sources"]] + [os.path.realpath(general["log_dir"])]
    if (any(os.path.commonpath((resolved, p)) in (resolved, p) for p in protected)
            or any(os.path.commonpath((resolved, root)) in (resolved, root) for root in roots)):
        raise WebError("页面配置、配置备份和口令文件必须位于备份源及日志目录以外，且不能与账本、锁、程序或凭据路径重叠")


def signature(path):
    try:
        value = os.stat(str(path))
        return (value.st_ino, value.st_mtime_ns, value.st_size)
    except OSError:
        return None


def _ledger_revision(config):
    path = os.path.realpath(config["general"]["db"])

    def revision(filename, optional=False):
        try:
            disk = os.lstat(filename)
        except FileNotFoundError:
            if optional:
                return None
            raise
        if not stat.S_ISREG(disk.st_mode):
            raise WebError("账本或其并发保护文件不是普通文件")
        if optional and disk.st_size == 0:
            return None
        return disk.st_dev, disk.st_ino, disk.st_size, disk.st_mtime_ns, disk.st_ctime_ns

    return path, revision(path), revision(path + "-wal", optional=True), revision(path + ".guard")


def lock_busy(path):
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise WebError("锁路径不是普通文件", 503)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(descriptor)


def effective_config(config):
    """Return the values rclone will actually use after destination overrides."""
    general = config["general"]
    destinations = []
    for dest in config["destinations"]:
        item = {"name": dest["name"], "missing_policy": dest.get("missing_policy", "keep"),
                "confirm_delete": bool(dest.get("confirm_delete", False)),
                "overrides": overridden_limits(dest)}
        item.update(effective_limits(general, dest))
        destinations.append(item)
    return {"general": effective_limits(general), "destinations": destinations}


def _config_version(content):
    return hashlib.sha256(content).hexdigest()


def _editable_settings(config):
    return {section: {key: config[section][key] for key in keys} for section, keys in EDITABLE.items()}


def _configured_destination(config, name):
    destination = next((dest for dest in config["destinations"] if dest["name"] == name), None)
    if destination is None:
        raise WebError("配置中没有此目的地", 404)
    return destination


def _deletion_mappings(config, destination):
    try:
        credentials = read_file(config["general"]["rclone_config"], CONFIG_MAX_BYTES).decode("utf-8")
        return deletion_mappings(config, destination, credentials)
    except (OSError, ValueError, ConfigError, WebError):
        raise WebError("目的地缺少有效的 WebDAV 配置，请在 NAS 上检查连接设置")


def _apply_settings(raw, config, settings, destination_limits, restore_from=None):
    updated = dict(raw)
    for section, values in settings.items():
        changes = {key: value for key, value in values.items()
                   if type(value) is not type(config[section][key]) or value != config[section][key]}
        if changes:
            result = dict(raw.get(section, {}))
            for key, value in changes.items():
                if restore_from is None:
                    result[key] = value
                elif key in restore_from.get(section, {}):
                    result[key] = restore_from[section][key]
                elif section == "rotation" and key == "destinations" and value != [dest["name"] for dest in config["destinations"]]:
                    result[key] = value
                else:
                    result.pop(key, None)
            if result or restore_from is None or section in restore_from:
                updated[section] = result
            else:
                updated.pop(section, None)
    if destination_limits:
        destinations = {dest["name"]: dict(dest) for dest in raw["destinations"]}
        for name, limits in destination_limits.items():
            if name not in destinations:
                raise WebError("只能修改已配置目的地的限额")
            if not isinstance(limits, dict) or set(limits).difference(DESTINATION_LIMIT_KEYS):
                raise WebError("目的地限额格式无效或包含不支持的字段")
            dest = destinations[name]
            for key, value in limits.items():
                if value is None:
                    dest.pop(key, None)
                else:
                    dest[key] = value
        updated["destinations"] = list(destinations.values())
    return updated


def compact_summary(value):
    keys = ("command", "status", "exit_code", "run_id", "started_at", "finished_at", "elapsed", "recovered",
            "exit_policy", "process_exit_code")
    result = {key: value[key] for key in keys if key in value}
    result.update(result_outcome(value))
    result["destinations"] = {}
    destinations = value.get("destinations", {})
    for name, data in (destinations.items() if isinstance(destinations, dict) else ()):
        if not isinstance(data, dict):
            continue
        result["destinations"][name] = {key: data[key] for key in (
            "planned", "uploaded", "bytes", "failed", "remaining", "pending", "deleted",
            "deletable", "delete_failed", "delete_deferred", "delete_skipped", "retry_waiting", "retry_stopped",
            "next_retry_at", "retry_destination", "blocked", "paused", "budget_exhausted", "checked", "passed", "downloaded") if key in data}
        if result.get("command") == "verify":
            result["destinations"][name]["errors"] = _text_list(data.get("errors"), limit=1)
    guard = value.get("change_guard", {})
    guard = guard if isinstance(guard, dict) else {}
    result["change_guard"] = {key: guard[key] for key in ("latched", "blocked", "reasons") if key in guard}
    reasons = guard.get("reasons", [])
    result["change_guard"]["reasons"] = [r[:2000] for r in reasons[:20] if isinstance(r, str)] if isinstance(reasons, list) else []
    warnings = value.get("warnings", [])
    result["warnings"] = [w[:2000] for w in warnings[:20] if isinstance(w, str)] if isinstance(warnings, list) else []
    if isinstance(value.get("error"), str):
        result["error"] = value["error"][:2000]
    rotation = value.get("rotation")
    selected = rotation.get("selected_destinations") if isinstance(rotation, dict) else None
    if not result["destinations"] and isinstance(selected, list):
        result["selected_destinations"] = [name for name in selected if isinstance(name, str)]
    return result


def _text_list(value, limit=20):
    if not isinstance(value, list):
        return []
    return [item[:2000] for item in value[:limit] if isinstance(item, str)]


def destination_history(destinations, history, archived_checks, running_id=None):
    result = {dest["name"]: {} for dest in destinations}
    for run in [*history, *archived_checks]:
        command = run.get("command")
        if command not in ("run", "verify") or (running_id and run.get("id") == running_id):
            continue
        if not run.get("complete", True):
            run = dict(run, status="interrupted", outcome="failed", severity="error",
                       error="缺少结束摘要，请在 NAS 核对本次任务日志。")
        stamp = run.get("finished_at") or run.get("started_at")
        if type(stamp) not in (float, int) or not 0 <= stamp <= 8640000000000:
            continue
        reports = run["destinations"]
        selected = run.get("selected_destinations") or run.get("activity", {}).get("destinations")
        fallback = selected if not reports and isinstance(selected, list) else []
        for name in reports or fallback:
            if not isinstance(name, str) or name not in result:
                continue
            report = reports.get(name, {})
            entry = {"id": run.get("id"), "time": stamp}
            if command == "verify":
                for key in ("checked", "passed", "failed", "downloaded"):
                    if type(report.get(key)) is int:
                        entry[key] = report[key]
                errors = report.get("errors") or []
                if errors or run.get("error"):
                    entry["error"] = errors[0] if errors else run["error"]
                passed = entry.get("checked", 0) > 0 and entry.get("passed") == entry["checked"]
                failed = bool(entry.get("failed") or entry.get("error") or (not report and run.get("severity") == "error"))
                entry["result"] = "failed" if failed else "passed" if passed else "unknown"
                fields = ["verification", "verification_issue"] if failed else ["verification"]
            else:
                outcome, status = run.get("outcome"), run.get("status")
                if len(reports) > 1 and not run.get("error") and status not in ("paused", "interrupted"):
                    exhausted = report.get("budget_exhausted") is True
                    local = {"command": "run", "exit_code": 8 if exhausted else 0, "destinations": {name: report}}
                    outcome = result_outcome(local)["outcome"]
                    status = "budget_exhausted" if exhausted else "failed" if outcome in ("failed", "partial") else "ok"
                entry.update(outcome=outcome, status=status)
                fields = ["backup", "success"] if outcome in ("success", "skipped") else ["backup"]
            for field in fields:
                if field not in result[name] or stamp > result[name][field]["time"]:
                    result[name][field] = entry
    return result


def _scalar_dict(value, skip=()):
    result = {}
    if not isinstance(value, dict):
        return result
    for key, item in value.items():
        if key in skip:
            continue
        if isinstance(item, str):
            result[key] = item[:2000]
        elif isinstance(item, (int, float, bool)) or item is None:
            result[key] = item
    return result


def _source_stats(value):
    result = {}
    if not isinstance(value, dict):
        return result
    for name, data in value.items():
        if not isinstance(data, dict):
            continue
        item = _scalar_dict(data, ("errors", "warnings", "sample", "unsafe_prefixes"))
        errors_value = data.get("errors")
        if isinstance(errors_value, list):
            item["errors"] = _text_list(errors_value)
        elif isinstance(errors_value, int) and not isinstance(errors_value, bool):
            item["errors_count"] = errors_value
        item["warnings"] = _text_list(data.get("warnings"))
        if isinstance(data.get("unsafe_prefixes"), list):
            item["unsafe_prefixes"] = _text_list(data.get("unsafe_prefixes"), limit=10)
        sample = data.get("sample")
        if isinstance(sample, list):
            item["sample"] = [_scalar_dict(row) for row in sample[:10] if isinstance(row, dict)]
        result[name] = item
    return result


def _retry_rows(value, limit=20):
    result = []
    if not isinstance(value, list):
        return result
    keys = ("path", "source", "state", "attempts", "next_retry_at", "reason")
    for row in value[:limit]:
        if isinstance(row, dict):
            item = {key: row[key] for key in keys if key in row}
            if isinstance(item.get("path"), str):
                item["path"] = item["path"][:1000]
            if isinstance(item.get("reason"), str):
                item["reason"] = item["reason"][:1000]
            result.append(item)
    return result


def detail_summary(value):
    """Return the complete, bounded run summary used by the detail page.

    The history list still uses compact_summary; this projection keeps per
    destination counters, per-source breakdowns, retry rows and guard context.
    """
    keys = ("command", "status", "exit_code", "run_id", "started_at", "finished_at",
            "elapsed", "recovered", "scanned", "new_count", "changed_count",
            "missing_count", "uploaded_count", "uploaded_bytes", "error_count", "log_dir",
            "exit_policy", "process_exit_code")
    result = {key: value[key] for key in keys if key in value}
    result.update(result_outcome(value))
    result["destinations"] = {}
    destinations = value.get("destinations", {})
    for name, data in (destinations.items() if isinstance(destinations, dict) else ()):
        if not isinstance(data, dict):
            continue
        item = _scalar_dict(data, ("files", "errors", "retry_files", "sources"))
        item["errors"] = _text_list(data.get("errors"))
        item["retry_files"] = _retry_rows(data.get("retry_files"))
        if isinstance(data.get("retry_destination"), dict):
            item["retry_destination"] = _scalar_dict(data["retry_destination"])
        item["sources"] = _source_stats(data.get("sources"))
        result["destinations"][name] = item
    result["sources"] = _source_stats(value.get("sources", {}))
    rotation = value.get("rotation")
    if isinstance(rotation, dict):
        result["rotation"] = _scalar_dict(rotation, ("order", "selected_destinations"))
        for key in ("order", "selected_destinations"):
            if isinstance(rotation.get(key), list):
                result["rotation"][key] = [str(item)[:100] for item in rotation[key][:50]]
    guard = value.get("change_guard")
    if isinstance(guard, dict):
        result["change_guard"] = _scalar_dict(guard, ("reasons", "sources", "hold"))
        result["change_guard"]["reasons"] = _text_list(guard.get("reasons"))
        result["change_guard"]["sources"] = _source_stats(guard.get("sources", {}))
        hold = guard.get("hold")
        if isinstance(hold, dict):
            result["change_guard"]["hold"] = _scalar_dict(hold, ("details",))
    else:
        result["change_guard"] = {}
    result["warnings"] = _text_list(value.get("warnings"))
    if isinstance(value.get("error"), str):
        result["error"] = value["error"][:2000]
    return result


def _event_logs(path):
    items = []
    try:
        for item in path.iterdir():
            if not item.is_file():
                continue
            if not (RCLONE_LOG_RE.fullmatch(item.name)
                    or (item.name.startswith("delete-") and item.name.endswith(".rclone.jsonl"))):
                continue
            try:
                metadata = item.stat()
            except OSError:
                continue
            items.append((metadata.st_mtime_ns, item.name, metadata.st_size))
    except OSError:
        return []
    return sorted(items)


def _parse_event_log(content):
    events, latest_stats = [], None
    for line in content.decode("utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        if isinstance(record.get("stats"), dict):
            stats = record["stats"]
            latest_stats = {key: stats[key] for key in ("bytes", "speed", "transfers", "totalTransfers", "totalBytes", "elapsedTime", "errors", "eta")
                            if isinstance(stats.get(key), (int, float)) and math.isfinite(stats[key])}
            latest_stats["time"] = record.get("time")
            active = stats.get("transferring", [])
            if isinstance(active, list):
                latest_stats["files"] = [{key: f[key] for key in ("name", "size", "bytes", "percentage", "speed") if key in f}
                                         for f in active[:3] if isinstance(f, dict)]
        elif record.get("level") in ("error", "fatal"):
            events.append({"time": record.get("time"), "path": str(record.get("object", ""))[:512],
                           "message": classify_error(record.get("msg", ""))["reason"], "kind": "error"})
        elif str(record.get("msg", "")).startswith(("Copied", "Moved")):
            events.append({"time": record.get("time"), "path": str(record.get("object", ""))[:512],
                           "message": "文件传输成功", "kind": "ok"})
        elif record.get("msg") == "Deleted":
            events.append({"time": record.get("time"), "path": str(record.get("object", ""))[:512],
                           "message": "已删除远端副本", "kind": "deleted"})
    return events, latest_stats


class Dashboard:
    def __init__(self, config_path, readonly=False):
        self.config_path = Path(os.path.abspath(os.path.expanduser(str(config_path))))
        self.backup_path = Path(str(self.config_path) + ".web-backup")
        self.readonly = readonly
        self.config = load_config(self.config_path)
        self.stats = None
        self.stats_key = None
        self.stats_at = 0
        self.archived_checks = []
        self.stats_checked = float("-inf")
        self.stats_note = ""
        self.history_at = float("-inf")
        self.history_cache = []
        self.event_cache = {}
        self.last_busy = None
        self.deletion_previews = {}

    def busy(self):
        return lock_busy(self.config["general"]["lock"]) or lock_busy(os.path.realpath(self.config["general"]["db"]) + ".guard")

    def _read_current_config(self):
        raw_bytes = read_file(self.config_path, CONFIG_MAX_BYTES)
        try:
            raw = decode_config(raw_bytes)
            config = validate_config(raw, self.config_path)
        except RecursionError:
            raise WebError("配置 JSON 嵌套过深，请检查本地配置文件")
        except (ValueError, UnicodeError, ConfigError) as exc:
            raise WebError("配置无效: %s" % exc)
        if config["general"]["log_dir"] != self.config["general"]["log_dir"]:
            self.history_at = float("-inf")
        self.config = config
        return raw_bytes, raw, config

    def _require_writable(self):
        if self.readonly:
            raise WebError("当前页面以只读模式启动", 403)

    def _rollback_candidate(self, raw, config, expected_backup=None):
        try:
            check_web_path(self.config_path, config)
            check_web_path(self.backup_path, config)
            backup_bytes = read_file(self.backup_path, CONFIG_MAX_BYTES)
        except (OSError, WebError):
            if expected_backup is not None:
                raise WebError("上份配置已不可用，请重新载入", 409, "VERSION_CONFLICT")
            return None
        backup_version = _config_version(backup_bytes)
        if expected_backup is not None and backup_version != expected_backup:
            raise WebError("上份配置已被其他操作更新，请重新载入", 409, "VERSION_CONFLICT")
        try:
            backup_raw = decode_config(backup_bytes)
            backup = validate_config(backup_raw, self.config_path)
            settings = _editable_settings(backup)
            current = _editable_settings(config)
            if set(settings["rotation"]["destinations"]) != set(current["rotation"]["destinations"]):
                settings["rotation"] = current["rotation"]
            previous_destinations = {dest["name"]: dest for dest in backup["destinations"]}
            destination_limits = {}
            for dest in config["destinations"]:
                previous = previous_destinations.get(dest["name"])
                if previous is not None:
                    diff = {key: previous.get(key) for key in DESTINATION_LIMIT_KEYS if previous.get(key) != dest.get(key)}
                    if diff:
                        destination_limits[dest["name"]] = diff
            if settings == current and not destination_limits:
                return None
            updated = _apply_settings(raw, config, settings, destination_limits, restore_from=backup_raw)
            validate_config(updated, self.config_path)
        except (ConfigError, OSError, ValueError, RecursionError):
            return None
        preview = {"backup_version": backup_version, "settings": settings, "destination_limits": destination_limits}
        return preview, updated

    def config_view(self):
        raw_bytes, raw, config = self._read_current_config()
        return {"version": _config_version(raw_bytes), "settings": _editable_settings(config),
                "sources": config["sources"], "destinations": config["destinations"],
                "blacklist": list(configured_blacklist(config)), "effective": effective_config(config),
                "readonly": self.readonly, "busy": self.busy(),
                "rollback_available": not self.readonly and self._rollback_candidate(raw, config) is not None}

    def rollback_view(self):
        self._require_writable()
        raw_bytes, raw, config = self._read_current_config()
        candidate = self._rollback_candidate(raw, config)
        if candidate is None:
            raise WebError("没有可恢复的上份设置", 404)
        preview, _ = candidate
        return {"version": _config_version(raw_bytes), **preview}

    def deletion_policy_view(self, name):
        raw_bytes, _, config = self._read_current_config()
        destination = _configured_destination(config, name)
        version = _config_version(raw_bytes)
        view = {"version": version, "destination": name, "policy": destination["missing_policy"],
                "readonly": self.readonly, "busy": self.busy(), "guard_enabled": config["change_guard"]["enabled"],
                "preview": None, "blocking_reason": None, "preview_token": None}
        if view["readonly"]:
            view["blocking_reason"] = "当前页面以只读模式启动"
        elif view["busy"]:
            view["blocking_reason"] = "备份或维护任务正在运行，结束后才能核对与修改"
        elif view["policy"] == "delete":
            return view
        elif not view["guard_enabled"]:
            view["blocking_reason"] = "请先启用异常变更保护并建立可信基准"
        else:
            try:
                ledger = _ledger_revision(config)
                mappings = _deletion_mappings(config, destination)
                db = Manifest(ledger[0], readonly=True, check_integrity=False)
                try:
                    deadline = time.monotonic() + 5
                    db.conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
                    preview, reason = recorded_deletion_preview(config, db, destination, mappings, DELETION_PREVIEW_LIMIT)
                    if reason:
                        view["blocking_reason"] = reason
                        return view
                    if (ledger != _ledger_revision(config) or mappings != _deletion_mappings(config, destination)
                            or raw_bytes != read_file(self.config_path, CONFIG_MAX_BYTES)):
                        view["blocking_reason"] = "账本、连接或配置已变化，请重新核对"
                        return view
                finally:
                    db.close()
            except LockBusy:
                view.update(busy=True, blocking_reason="备份或维护任务正在运行，结束后才能核对与修改")
                return view
            except (ScannerError, WebError) as exc:
                view["blocking_reason"] = str(exc)
                return view
            except (OSError, ValueError, sqlite3.DatabaseError):
                view["blocking_reason"] = "无法读取最近的账本或预览超时，请在 NAS 检查后重试"
                return view
            now = time.monotonic()
            self.deletion_previews = {key: entry for key, entry in self.deletion_previews.items() if entry[0] > now}
            if len(self.deletion_previews) >= 32:
                self.deletion_previews.pop(next(iter(self.deletion_previews)))
            token = secrets.token_urlsafe(24)
            identity = tuple(signature for _, _, signature in mappings)
            self.deletion_previews[token] = (now + DELETION_PREVIEW_TTL, version, name, ledger, identity)
            view.update(preview=preview, preview_token=token)
        return view

    def _confirm_deletion_preview(self, payload, config, destination):
        if not config["change_guard"]["enabled"]:
            raise WebError("未启用异常变更保护，不能启用镜像删除")
        token = payload["preview_token"]
        preview = self.deletion_previews.get(token)
        if (preview is not None and preview[0] > time.monotonic()
                and preview[1:3] == (payload["version"], destination["name"])):
            try:
                ledger = _ledger_revision(config)
                identity = tuple(signature for _, _, signature in _deletion_mappings(config, destination))
                if preview[3:] == (ledger, identity):
                    self.deletion_previews.pop(token)
                    return
            except (OSError, WebError):
                pass
        raise WebError("删除预览已过期或账本、连接发生变化，请重新核对", 409, "PREVIEW_STALE")

    def save_deletion_policy(self, payload):
        self._require_writable()
        if not isinstance(payload, dict) or payload.get("policy") not in ("keep", "delete"):
            raise WebError("删除策略请求格式无效")
        policy = payload["policy"]
        keys = {"destination", "version", "policy"}
        if policy == "delete":
            keys.update(("preview_token", "confirmation"))
        if set(payload) != keys or not all(isinstance(value, str) for value in payload.values()):
            raise WebError("删除策略请求格式无效")
        name = payload["destination"]
        if policy == "delete" and payload["confirmation"] != name:
            raise WebError("必须输入完整的目的地名称以确认镜像删除")

        def apply(raw, config):
            destination = _configured_destination(config, name)
            if destination["missing_policy"] == policy:
                return raw
            if policy == "delete":
                self._confirm_deletion_preview(payload, config, destination)
            return {**raw, "destinations": [dict(dest, missing_policy=policy, confirm_delete=policy == "delete")
                                            if dest["name"] == name else dest for dest in raw["destinations"]]}

        return self._update_config(payload["version"], apply)

    def _publish_config(self, raw_bytes, content):
        staging = Path(tempfile.mkdtemp(prefix=".sync-scanner-config-", dir=self.config_path.parent))
        proposed, previous = staging / "next.json", staging / "previous.json"
        preserve_previous = False
        try:
            atomic_write(proposed, content)
            atomic_write(previous, raw_bytes)
            if read_file(self.config_path, CONFIG_MAX_BYTES) != raw_bytes:
                raise WebError("配置已被其他操作更新，请重新载入后修改", 409, "VERSION_CONFLICT")
            directory_fd = os.open(self.config_path.parent, os.O_RDONLY)
            try:
                os.replace(proposed, self.config_path)
                try:
                    os.replace(previous, self.backup_path)
                except OSError:
                    try:
                        os.replace(previous, self.config_path)
                    except OSError as exc:
                        preserve_previous = True
                        raise WebError("保存未完全完成，请在 NAS 核对配置。写入前的版本保留在 %s" % previous,
                                       503, "INCOMPLETE_PUBLISH") from exc
                    os.fsync(directory_fd)
                    raise
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if not preserve_previous:
                proposed.unlink(missing_ok=True)
                previous.unlink(missing_ok=True)
                staging.rmdir()

    def _update_config(self, version, apply):
        raw_bytes, raw, config = self._read_current_config()
        check_web_path(self.config_path, config)
        check_web_path(self.backup_path, config)
        general = config["general"]
        with RunLock(general["lock"]):
            guard_fd = None
            try:
                guard_path = os.path.realpath(general["db"]) + ".guard"
                if os.path.exists(guard_path):
                    guard_fd = os.open(guard_path, os.O_RDONLY | os.O_NOFOLLOW)
                    try:
                        fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise LockBusy()
                current_bytes = read_file(self.config_path, CONFIG_MAX_BYTES)
                if current_bytes != raw_bytes or version != _config_version(current_bytes):
                    raise WebError("配置已被其他操作更新，请重新载入后修改", 409, "VERSION_CONFLICT")
                updated = apply(raw, config)
                try:
                    validate_config(updated, self.config_path)
                except ConfigError as exc:
                    raise WebError(str(exc), field=exc.field) from exc
                if updated != raw:
                    content = (json.dumps(updated, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                    if len(content) > CONFIG_MAX_BYTES:
                        raise WebError("保存后的配置超过页面读取上限，请在 NAS 上修改", 413)
                    self._publish_config(raw_bytes, content)
            finally:
                if guard_fd is not None:
                    os.close(guard_fd)
        if updated != raw:
            self.stats_key = None
            self.stats_checked = float("-inf")
        return self.config_view()

    def save_config(self, payload):
        self._require_writable()
        allowed = {"version", "settings", "destination_limits", "blacklist"}
        if (not isinstance(payload, dict) or not isinstance(payload.get("version"), str)
                or not payload.keys() <= allowed or len(payload) < 2):
            raise WebError("配置请求格式无效")
        settings = payload.get("settings", {})
        if not isinstance(settings, dict) or not settings.keys() <= EDITABLE.keys():
            raise WebError("只能修改页面列出的配置项")
        for section, values in settings.items():
            if not isinstance(values, dict) or not values.keys() <= set(EDITABLE[section]):
                raise WebError("%s 配置项包含不支持的字段" % section)
        destination_limits = payload.get("destination_limits", {})
        if not isinstance(destination_limits, dict):
            raise WebError("目的地限额格式无效")
        blacklist = payload.get("blacklist")
        if "blacklist" in payload:
            if not isinstance(blacklist, list) or any(not isinstance(path, str) for path in blacklist):
                raise WebError("排除路径必须是精确的源相对路径数组", field="general.blacklist")
            blacklist = list(dict.fromkeys(blacklist))
            if len(blacklist) > WEB_BLACKLIST_LIMIT:
                raise WebError("为兼容 NAS 上的旧版 SQLite，页面最多保存 %d 条不同的排除路径" % WEB_BLACKLIST_LIMIT,
                               field="general.blacklist")

        def apply(raw, config):
            updated = _apply_settings(raw, config, settings, destination_limits)
            if blacklist is not None and blacklist != config["general"]["blacklist"]:
                updated["general"] = dict(updated.get("general", {}), blacklist=blacklist)
            return updated

        return self._update_config(payload["version"], apply)

    def rollback_config(self, payload):
        self._require_writable()
        if (not isinstance(payload, dict) or set(payload) != {"version", "backup_version"}
                or not all(isinstance(value, str) for value in payload.values())):
            raise WebError("回滚请求格式无效")

        def apply(raw, config):
            candidate = self._rollback_candidate(raw, config, payload["backup_version"])
            if candidate is None:
                raise WebError("没有可恢复的上份设置", 404)
            _, updated = candidate
            return updated

        return self._update_config(payload["version"], apply)

    def run_directory(self, name):
        if not RUN_DIR_RE.fullmatch(name):
            raise WebError("运行记录不存在", 404)
        root = Path(self.config["general"]["log_dir"])
        path = root / name
        if root.is_symlink() or path.is_symlink() or not path.is_dir():
            raise WebError("运行记录不存在或已被清理", 404)
        return path

    def history(self):
        if time.monotonic() - self.history_at < 5:
            return self.history_cache
        root = Path(self.config["general"]["log_dir"])
        names = []
        if root.is_symlink():
            raise WebError("日志目录不能是符号链接", 503)
        try:
            with os.scandir(str(root)) as entries:
                for index, entry in enumerate(entries):
                    if index >= 2000:
                        break
                    try:
                        if RUN_DIR_RE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                            names.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            pass
        result = []
        for _, name in heapq.nlargest(50, names):
            try:
                path = self.run_directory(name)
            except WebError:
                continue  # The uploader may rotate a log directory meanwhile.
            summary = read_json(path / "summary.json")
            activity = read_json(path / "activity.json")
            if not summary and not activity:
                continue
            item = compact_summary(summary or activity)
            item.update(id=name, complete=bool(summary), activity=activity)
            result.append(item)
        self.history_cache, self.history_at = result, time.monotonic()
        return result

    def _event_index(self, path):
        entries = _event_logs(path)
        signature = tuple((name, mtime, size) for mtime, name, size in entries)
        cached = self.event_cache.get(path.name)
        if cached and cached[0] == signature:
            return cached[1:]
        segments, events, latest_stats = [], [], None
        truncated, consumed = False, 0
        # Read the newest logs first so a pathological run cannot make the
        # oldest history crowd out recent events. Each file is capped; when a
        # file is larger than the cap only its tail is parsed.
        for _, name, size in reversed(entries):
            if consumed >= EVENT_TOTAL_LOG_BYTES:
                truncated = True
                break
            limit = min(EVENT_LOG_MAX_BYTES, EVENT_TOTAL_LOG_BYTES - consumed)
            try:
                if size > limit:
                    content = read_file(path / name, min(EVENT_LOG_TAIL_BYTES, limit), tail=True)
                    truncated = True
                else:
                    content = read_file(path / name, limit)
            except (OSError, WebError):
                content = b""
                truncated = True
            consumed += len(content)
            segment, stats = _parse_event_log(content)
            if stats is not None and latest_stats is None:
                latest_stats = stats
            if segment:
                segments.append(segment)
        for segment in reversed(segments):
            events.extend(segment)
        if len(events) > EVENT_TOTAL_LIMIT:
            events = events[-EVENT_TOTAL_LIMIT:]
            truncated = True
        value = (events, latest_stats, len(entries), truncated)
        self.event_cache[path.name] = (signature,) + value
        while len(self.event_cache) > 3:
            self.event_cache.pop(next(iter(self.event_cache)))
        return value

    def run_detail(self, name, event_page=1, event_kind="all", event_path=""):
        if event_kind not in ("all", "error", "ok", "deleted") or len(event_path) > 512:
            raise WebError("请选择有效的事件类型，路径最多 512 个字符")
        path = self.run_directory(name)
        summary = detail_summary(read_json(path / "summary.json"))
        activity = read_json(path / "activity.json")
        events, latest_stats, log_count, truncated = self._event_index(path)
        available = len(events)
        if event_kind != "all":
            events = [event for event in events if event["kind"] == event_kind]
        if event_path:
            needle = event_path.casefold()
            events = [event for event in events if needle in event["path"].casefold()]
        try:
            page = int(event_page)
        except (TypeError, ValueError):
            page = 1
        total = len(events)
        pages = max(1, (total + EVENT_PAGE_SIZE - 1) // EVENT_PAGE_SIZE)
        page = min(max(1, page), pages)
        # Page 1 is the newest page; within a page events stay chronological.
        end = total - (page - 1) * EVENT_PAGE_SIZE
        start = max(0, end - EVENT_PAGE_SIZE)
        page_events = events[start:end] if total else []
        return {"id": name, "summary": summary, "activity": activity, "stats": latest_stats,
                "events": page_events, "event_total": total, "event_available": available, "event_page": page,
                "event_pages": pages, "event_page_size": EVENT_PAGE_SIZE,
                "event_has_newer": page > 1, "event_has_older": page < pages,
                "event_truncated": truncated, "log_files": log_count,
                "note": "文件事件按批次日志汇总，最新在前；每页 %d 条。" % EVENT_PAGE_SIZE}

    def snapshot(self):
        raw_bytes, _, config = self._read_current_config()
        busy = self.busy()
        if busy != self.last_busy:
            self.history_at, self.last_busy = float("-inf"), busy
        general = self.config["general"]
        database_path = os.path.realpath(general["db"])
        # A crashed writer may commit only to WAL, leaving the database's
        # metadata unchanged. Invalidate cached counts without reading WAL;
        # the normal readonly guard will require recovery before recalculating.
        version = _config_version(raw_bytes)
        key = (version, signature(database_path), signature(database_path + "-wal"),
               signature(general["rclone_config"]))
        retry_due = self.stats and any(
            (d["retry_waiting"] or d["retry_destination"]["state"] == "waiting")
            and d["next_retry_at"] is not None and d["next_retry_at"] <= time.time()
            for d in self.stats["destinations"].values())
        if (key != self.stats_key or retry_due) and not busy and time.monotonic() - self.stats_checked >= 60:
            self.stats_checked = time.monotonic()
            try:
                # No integrity sweep per refresh. The normal CLI still checks
                # integrity; this snapshot is cached until the ledger changes.
                db = Manifest(general["db"], readonly=True, check_integrity=False)
                try:
                    deadline = time.monotonic() + 5
                    db.conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
                    stats = read_status(self.config, db, self.config["destinations"])
                    stats.pop("last_run", None)
                    self.archived_checks = [compact_summary(item) for item in db.verification_summaries()]
                    self.stats = stats
                finally:
                    db.close()
                self.stats_key, self.stats_at = key, time.time()
                self.stats_note = ""
            except (ScannerError, sqlite3.DatabaseError, OSError) as exc:
                self.stats_note = "账本统计暂不可读：%s" % exc
        stale = self.stats_key != key or busy
        history = self.history()
        current = None
        if history and not history[0]["complete"]:
            try:
                current = self.run_detail(history[0]["id"])
                activity = current["activity"]
                running = busy and activity.get("phase") != "finished" and not current["summary"].get("outcome")
                if running and lock_busy(general["lock"]):
                    owner = read_json(general["lock"])
                    started, acquired = activity.get("started_at"), owner.get("started_at")
                    running = (owner.get("pid") == activity.get("pid") and isinstance(started, (int, float))
                               and isinstance(acquired, (int, float)) and started >= acquired)
                current["running"] = running
            except WebError:
                pass  # Log retention can remove an old unfinished run.
        _, rotation = select_for_command(self.config, "status")
        return {"now": time.time(), "busy": busy, "config_version": version, "rotation": rotation,
                "destination_history": destination_history(config["destinations"], history, self.archived_checks,
                                                           current["id"] if current and current["running"] else None),
                "ledger": self.stats, "ledger_at": self.stats_at or None, "stale": stale,
                "note": self.stats_note, "current": current, "history": history,
                "destinations": self.config["destinations"], "sources": self.config["sources"],
                "effective": effective_config(config),
                "readonly": self.readonly, "refresh_seconds": 15}
