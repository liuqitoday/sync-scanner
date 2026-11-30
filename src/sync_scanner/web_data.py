"""Bounded, cached dashboard reads; no source scans or remote operations."""

import fcntl
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .config import load_config, validate_config, _no_duplicate_keys
from .db import Manifest
from .errors import ConfigError, LockBusy, ScannerError
from .retry import classify_error
from .rotation import select_for_command
from .runtime import RunLock, atomic_write
from .service import Service


EDITABLE = {
    "general": ("bwlimit", "max_transfer", "max_duration", "timeout", "tpslimit", "batch_size", "max_file_size", "low_level_retries"),
    "rotation": ("enabled", "start_date", "utc_offset", "destinations"),
    "retry": ("enabled", "max_attempts", "initial_delay", "max_delay", "multiplier", "jitter", "wait_in_run"),
    "change_guard": ("enabled", "max_affected_files", "max_affected_ratio", "min_affected_files"),
}
RUN_NAME = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]+-[A-Za-z0-9_-]+$")
LOG_NAME = re.compile(r"^[0-9]{6}\.rclone\.jsonl$")


class WebError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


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


LIMIT_KEYS = ("bwlimit", "max_transfer", "max_duration", "timeout", "contimeout")


def effective_config(config):
    """Return the values rclone will actually use after destination overrides."""
    general = config["general"]
    destinations = []
    for dest in config["destinations"]:
        item = {"name": dest["name"],
                "overrides": [key for key in LIMIT_KEYS if key in dest]}
        for key in LIMIT_KEYS:
            item[key] = dest.get(key, general[key])
        destinations.append(item)
    return {"general": {key: general[key] for key in LIMIT_KEYS},
            "destinations": destinations}


def compact_summary(value):
    keys = ("command", "status", "exit_code", "run_id", "started_at", "finished_at", "elapsed", "recovered")
    result = {key: value[key] for key in keys if key in value}
    result["destinations"] = {}
    destinations = value.get("destinations", {})
    for name, data in (destinations.items() if isinstance(destinations, dict) else ()):
        if not isinstance(data, dict):
            continue
        result["destinations"][name] = {key: data[key] for key in (
            "planned", "uploaded", "bytes", "failed", "remaining", "pending", "retry_waiting", "retry_stopped",
            "next_retry_at", "retry_destination", "blocked", "paused") if key in data}
    guard = value.get("change_guard", {})
    guard = guard if isinstance(guard, dict) else {}
    result["change_guard"] = {key: guard[key] for key in ("latched", "blocked", "reasons") if key in guard}
    reasons = guard.get("reasons", [])
    result["change_guard"]["reasons"] = [r[:2000] for r in reasons[:20] if isinstance(r, str)] if isinstance(reasons, list) else []
    warnings = value.get("warnings", [])
    result["warnings"] = [w[:2000] for w in warnings[:20] if isinstance(w, str)] if isinstance(warnings, list) else []
    if isinstance(value.get("error"), str):
        result["error"] = value["error"][:2000]
    return result


class Dashboard:
    def __init__(self, config_path, readonly=False):
        self.config_path = Path(os.path.abspath(os.path.expanduser(str(config_path))))
        self.readonly = readonly
        self.config = load_config(self.config_path)
        self.stats = None
        self.stats_key = None
        self.stats_at = 0
        self.stats_checked = float("-inf")
        self.stats_note = ""
        self.history_at = float("-inf")
        self.history_cache = []
        self.last_busy = None

    def busy(self):
        return lock_busy(self.config["general"]["lock"]) or lock_busy(os.path.realpath(self.config["general"]["db"]) + ".guard")

    def config_view(self):
        raw_bytes = read_file(self.config_path, 128 * 1024)
        try:
            raw = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
            config = validate_config(raw, self.config_path)
            if config["general"]["log_dir"] != self.config["general"]["log_dir"]:
                self.history_at = float("-inf")
            self.config = config
        except RecursionError:
            raise WebError("配置 JSON 嵌套过深，请检查本地配置文件")
        except (ValueError, UnicodeError, ConfigError) as exc:
            raise WebError("配置无效: %s" % exc)
        settings = {section: {key: self.config[section][key] for key in keys} for section, keys in EDITABLE.items()}
        return {"version": hashlib.sha256(raw_bytes).hexdigest(), "settings": settings,
                "sources": self.config["sources"], "destinations": self.config["destinations"],
                "blacklist": list(self.config["general"].get("blacklist", [])),
                "effective": effective_config(self.config),
                "readonly": self.readonly, "busy": self.busy()}

    def save_config(self, payload):
        if self.readonly:
            raise WebError("当前页面以只读模式启动", 403)
        if not isinstance(payload, dict) or set(payload) != {"version", "settings"}:
            raise WebError("配置请求格式无效")
        self.config_view()
        check_web_path(self.config_path, self.config)
        check_web_path(str(self.config_path) + ".web-backup", self.config)
        settings = payload["settings"]
        if not isinstance(settings, dict) or set(settings) != set(EDITABLE):
            raise WebError("只能修改页面列出的配置项")
        for section, keys in EDITABLE.items():
            if not isinstance(settings[section], dict) or set(settings[section]) != set(keys):
                raise WebError("%s 配置项不完整或包含不支持的字段" % section)
        # Paths/executable/credentials are not writable via this endpoint.
        with RunLock(self.config["general"]["lock"]):
            guard_fd = None
            try:
                guard_path = os.path.realpath(self.config["general"]["db"]) + ".guard"
                if os.path.exists(guard_path):
                    guard_fd = os.open(guard_path, os.O_RDONLY | os.O_NOFOLLOW)
                    try:
                        fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise LockBusy()
                raw_bytes = read_file(self.config_path, 128 * 1024)
                if payload["version"] != hashlib.sha256(raw_bytes).hexdigest():
                    raise WebError("配置已被其他操作更新，请重新载入后修改", 409)
                raw = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
                for section, values in settings.items():
                    raw.setdefault(section, {}).update(values)
                try:
                    validate_config(raw, self.config_path)
                except ConfigError as exc:
                    raise WebError(str(exc))
                content = (json.dumps(raw, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                atomic_write(str(self.config_path) + ".web-backup", raw_bytes)
                atomic_write(self.config_path, content)
                directory_fd = os.open(str(self.config_path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                if guard_fd is not None:
                    os.close(guard_fd)
        self.stats_key = None
        self.stats_checked = float("-inf")
        return self.config_view()

    def run_directory(self, name):
        if not RUN_NAME.fullmatch(name):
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
                        if RUN_NAME.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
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

    def run_detail(self, name):
        path = self.run_directory(name)
        summary = compact_summary(read_json(path / "summary.json"))
        activity = read_json(path / "activity.json")
        log_name = activity.get("log_file", "")
        if not isinstance(log_name, str) or not LOG_NAME.fullmatch(log_name):
            log_name = max((p.name for p in path.iterdir() if LOG_NAME.fullmatch(p.name)), default="")
        events, latest_stats = [], None
        if log_name:
            try:
                content = read_file(path / log_name, 64 * 1024, tail=True)
            except (OSError, WebError):
                content = b""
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
                elif str(record.get("msg", "")).startswith("Copied"):
                    events.append({"time": record.get("time"), "path": str(record.get("object", ""))[:512],
                                   "message": "文件传输成功", "kind": "ok"})
        return {"id": name, "summary": summary, "activity": activity, "stats": latest_stats,
                "events": events[-40:], "note": "仅显示最近一批日志末尾 64 KiB，最多 40 条事件；流量是 rclone 计数。"}

    def snapshot(self):
        config_view = self.config_view()
        busy = config_view["busy"]
        if busy != self.last_busy:
            self.history_at, self.last_busy = float("-inf"), busy
        general = self.config["general"]
        database_path = os.path.realpath(general["db"])
        # A crashed writer may commit only to WAL, leaving the database's
        # metadata unchanged. Invalidate cached counts without reading WAL;
        # the normal readonly guard will require recovery before recalculating.
        key = (config_view["version"], signature(database_path), signature(database_path + "-wal"),
               signature(general["rclone_config"]))
        retry_due = self.stats and any(d["retry_waiting"] and d["next_retry_at"] is not None
                                      and d["next_retry_at"] <= time.time() for d in self.stats["destinations"].values())
        if (key != self.stats_key or retry_due) and not busy and time.monotonic() - self.stats_checked >= 60:
            self.stats_checked = time.monotonic()
            try:
                # No integrity sweep per refresh. The normal CLI still checks
                # integrity; this snapshot is cached until the ledger changes.
                db = Manifest(general["db"], readonly=True, check_integrity=False)
                try:
                    deadline = time.monotonic() + 5
                    db.conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
                    self.stats = Service(self.config, db).status(self.config["destinations"])
                    self.stats.pop("last_run", None)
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
                current["running"] = busy
            except WebError:
                pass  # Log retention can remove an old unfinished run.
        _, rotation = select_for_command(self.config, "status")
        return {"now": time.time(), "busy": busy, "rotation": rotation,
                "ledger": self.stats, "ledger_at": self.stats_at or None, "stale": stale,
                "note": self.stats_note, "current": current, "history": history,
                "destinations": self.config["destinations"], "sources": self.config["sources"],
                "readonly": self.readonly, "refresh_seconds": 15}
