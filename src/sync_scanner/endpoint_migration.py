"""Preserve ledger evidence when adding the WebDAV account to fingerprints."""

import argparse
import configparser
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
from urllib.parse import quote, urlsplit

from .config import load_config, validate_config
from .db import Manifest, fingerprint
from .errors import ConfigError, LockBusy, ScannerError
from .runtime import RunLock


IDENTITY_KEYS = ("type", "url", "vendor", "root_folder_id", "user")
REWRITTEN_TABLES = {"source_dest", "upload", "batch", "retry_file", "retry_destination"}


def _signature(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)


def _read_private_input(path):
    """Read a bounded, stable regular input; never follow its final link."""
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
            raise ConfigError("迁移配置必须是至多 1 MiB 的普通文件，不能是符号链接或特殊文件")
        content = stream.read(1024 * 1024 + 1)
        signature = _signature(metadata)
        if (len(content) > 1024 * 1024 or _signature(os.fstat(stream.fileno())) != signature
                or _signature(os.lstat(str(path))) != signature):
            raise ConfigError("迁移配置在读取期间发生变化，请重新执行")
    return content, signature


def _endpoints(path):
    content, signature = _read_private_input(path)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(content.decode("utf-8"))
    except (configparser.Error, UnicodeError) as exc:
        raise ConfigError("无法解析迁移所需的 rclone 配置") from exc
    return {name: {key: parser[name].get(key) for key in IDENTITY_KEYS}
            for name in parser.sections()}, signature


def _check_inputs(inputs):
    for path, expected in inputs.items():
        if _signature(os.lstat(str(path))) != expected:
            raise ConfigError("迁移期间配置发生变化，事务未提交；请重新执行")


def _check_run_lock(path):
    """Reject an active task without creating or rewriting its PID file."""
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ScannerError("运行锁不是普通文件")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockBusy()
    finally:
        os.close(descriptor)


def _config(config_path, db_path):
    config_path = Path(os.path.abspath(os.path.expanduser(str(config_path))))
    _, signature = _read_private_input(config_path)
    config = load_config(config_path)
    if db_path is not None:
        config["general"]["db"] = os.path.abspath(os.path.expanduser(str(db_path)))
        config = validate_config(config, config_path)
    _check_inputs({config_path: signature})
    return config_path, config, signature


def _destination_identity(signatures):
    return hashlib.sha256(json.dumps(sorted(signatures)).encode("utf-8")).hexdigest()


def _file_count(conn, table, sid, did, signature):
    if table == "batch":
        return conn.execute("SELECT count(*) FROM batch WHERE source_id=? AND dest_id=? AND fingerprint=?",
                            (sid, did, signature)).fetchone()[0]
    return conn.execute("SELECT count(*) FROM " + table + " WHERE dest_id=? AND fingerprint=? "
                        "AND file_id IN (SELECT id FROM file WHERE source_id=?)",
                        (did, signature, sid)).fetchone()[0]


def analyze(conn, config, endpoints=None):
    """Plan exact old-to-new rewrites; unrelated historical evidence is retained."""
    if conn.execute("PRAGMA user_version").fetchone()[0] != 3:
        raise ScannerError("指纹迁移只支持 schema 3 账本；请先保留一致备份并处理 schema 升级")
    sources = {source["name"]: source for source in config["sources"]}
    rows, problems = [], []
    for dest in config["destinations"]:
        record = conn.execute("SELECT id FROM destination WHERE name=?", (dest["name"],)).fetchone()
        if record is None:
            problems.append("%s: 目的地未登记，不能迁移" % dest["name"])
            continue
        did = record["id"]
        old_sigs, new_sigs = [], []
        for mapping in dest["maps"]:
            source = sources[mapping["source"]]
            state = conn.execute("""SELECT sd.*,s.local_root,d.remote FROM source_dest sd
                JOIN source s ON s.id=sd.source_id JOIN destination d ON d.id=sd.dest_id
                WHERE s.name=? AND d.id=?""", (source["name"], did)).fetchone()
            if state is None:
                problems.append("%s/%s: 缺少映射记录" % (dest["name"], source["name"]))
                continue
            old = fingerprint(config, source, dest, mapping, legacy=True, endpoints=endpoints)
            new = fingerprint(config, source, dest, mapping, endpoints=endpoints)
            old_sigs.append(old)
            new_sigs.append(new)
            sid = state["source_id"]
            label = "%s/%s" % (dest["name"], source["name"])
            if (state["fingerprint"] not in (old, new) or state["local_root"] != source["root"]
                    or state["remote"] != dest["remote"] or state["remote_base"] != mapping["remote_base"]):
                problems.append(label + ": 映射或旧指纹不匹配；不能用迁移接受实际端点/路径变化")
                continue
            foreign = conn.execute("""SELECT count(*) FROM upload WHERE dest_id=? AND fingerprint NOT IN (?,?)
                AND file_id IN (SELECT id FROM file WHERE source_id=?)""", (did, old, new, sid)).fetchone()[0]
            if foreign:
                problems.append(label + ": upload 存在未知指纹，不能自动重绑证据")
                continue
            counts = {"source_dest": int(old != new and state["fingerprint"] == old)}
            for table in ("upload", "batch", "retry_file"):
                counts[table] = _file_count(conn, table, sid, did, old) if old != new else 0
            if (old != new and state["fingerprint"] == new and any(counts.values())
                    and not (state["parity_at"] and state["adopted_at"])):
                problems.append(label + ": 升级前审批已丢失，请恢复升级前一致备份；不能凭空补回审批")
                continue
            rows.append({"dest": dest["name"], "source": source["name"], "sid": sid, "did": did,
                         "old": old, "new": new, "counts": counts,
                         "action": "migrate" if any(counts.values()) else "already"})
        if len(old_sigs) != len(dest["maps"]):
            continue
        old_dest, new_dest = _destination_identity(old_sigs), _destination_identity(new_sigs)
        retry = conn.execute("SELECT fingerprint FROM retry_destination WHERE dest_id=?", (did,)).fetchone()
        count = 0
        if retry is not None:
            if retry["fingerprint"] not in (old_dest, new_dest):
                problems.append("%s: retry_destination 指纹未知" % dest["name"])
            count = int(old_dest != new_dest and retry["fingerprint"] == old_dest)
        rows.append({"dest": dest["name"], "source": "*retry_destination*", "sid": None, "did": did,
                     "old": old_dest, "new": new_dest, "counts": {"retry_destination": count},
                     "action": "migrate" if count else "already"})
    return rows, problems


def _plan(conn, config, endpoints):
    rows, problems = analyze(conn, config, endpoints)
    if problems:
        raise ConfigError("拒绝迁移：" + "; ".join(problems))
    return rows


def _proof(path, config, current, rows, inputs):
    if path is None:
        raise ConfigError("实际迁移必须提供 --previous-rclone-config 升级前的 rclone.conf；旧指纹无法证明账号未变")
    previous_path = Path(os.path.abspath(os.path.expanduser(str(path))))
    previous, signature = _endpoints(previous_path)
    if signature[:2] == inputs[Path(config["general"]["rclone_config"])][:2]:
        raise ConfigError("升级前证明必须是独立保存的 rclone.conf，不能使用当前文件或其硬链接")
    needed = {row["dest"] for row in rows if row["action"] == "migrate"}
    for dest in config["destinations"]:
        if dest["name"] not in needed:
            continue
        remote = dest["remote"]
        old, new = previous.get(remote), current.get(remote)
        if old is None or new is None or any(old[key] != new[key] for key in IDENTITY_KEYS):
            raise ConfigError("目的地 %s 的升级前端点或账号与当前不同，不能迁移旧成功记录" % dest["name"])
        try:
            url = urlsplit(new["url"] or "")
            valid = (new["type"] == "webdav" and url.scheme in ("http", "https")
                     and url.hostname and not url.username and not url.password and not url.query and not url.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("迁移目的地需要有效的 type=webdav 和无内嵌凭据的 URL")
    inputs[previous_path] = signature


def apply_rewrites(conn, rows):
    """Rewrite only matching fingerprint cells, including a partial prior rewrite."""
    changed = 0
    for row in rows:
        if row["action"] != "migrate":
            continue
        sid, did, old, new = row["sid"], row["did"], row["old"], row["new"]
        if sid is None:
            changed += conn.execute("UPDATE retry_destination SET fingerprint=? WHERE dest_id=? AND fingerprint=?",
                                    (new, did, old)).rowcount
            continue
        changed += conn.execute("UPDATE source_dest SET fingerprint=? WHERE source_id=? AND dest_id=? AND fingerprint=?",
                                (new, sid, did, old)).rowcount
        for table in ("upload", "retry_file"):
            changed += conn.execute("UPDATE " + table + " SET fingerprint=? WHERE dest_id=? AND fingerprint=? "
                                    "AND file_id IN (SELECT id FROM file WHERE source_id=?)",
                                    (new, did, old, sid)).rowcount
        changed += conn.execute("UPDATE batch SET fingerprint=? WHERE source_id=? AND dest_id=? AND fingerprint=?",
                                (new, sid, did, old)).rowcount
    return changed


def _state(conn):
    """Stream every non-migrated value into a digest, with bounded Python memory."""
    digest = hashlib.sha256()
    counts = {}
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        columns = [row[1] for row in conn.execute("PRAGMA table_info(" + quoted + ")")
                   if not (table in REWRITTEN_TABLES and row[1] == "fingerprint")]
        projection = ",".join('"' + column.replace('"', '""') + '"' for column in columns)
        digest.update(json.dumps([table, columns]).encode("utf-8"))
        count = 0
        for row in conn.execute("SELECT " + projection + " FROM " + quoted + " ORDER BY rowid"):
            digest.update((json.dumps(tuple(row), ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8"))
            count += 1
        counts[table] = count
    return digest.hexdigest(), counts


def _backup(conn, path):
    # A separate reader can copy committed data while BEGIN IMMEDIATE prevents
    # all writers. Backing up the writer itself can stall SQLite's backup API.
    descriptor, name = tempfile.mkstemp(prefix=path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S") + "-",
                                        dir=str(path.parent))
    os.close(descriptor)
    reader = target = None
    try:
        reader = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=ro", uri=True, timeout=0)
        target = sqlite3.connect(name, timeout=0)
        reader.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    finally:
        try:
            if target is not None:
                target.close()
        finally:
            if reader is not None:
                reader.close()
    with open(name, "rb") as stream:
        os.fsync(stream.fileno())
    descriptor = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return name


def _result(rows, apply, backup=None, changed=0, table_counts=None):
    pending = sum(sum(row["counts"].values()) for row in rows)
    return {"command": "migrate-endpoint-fingerprint", "exit_code": 0, "status": "ok",
            "applied": bool(apply and changed), "planned_rewrites": pending,
            "pending_rewrites": 0 if changed else pending,
            "changed": changed, "backup": backup, "mappings": rows,
            "table_counts": table_counts or {},
            "note": ("指纹已迁移，审批、成功记录、重试计数和文件元数据保持不变" if changed
                     else "所有指纹已是当前版本，无需迁移" if not pending
                     else "干跑完成；确认升级前账号/端点未变并提供 --previous-rclone-config 后才能 --apply")}


def _migrate(config_path, apply=False, previous_rclone_config=None, db_path=None):
    config_path, config, config_sig = _config(config_path, db_path)
    _check_run_lock(config["general"]["lock"])
    endpoint_path = Path(config["general"]["rclone_config"])
    endpoints, endpoint_sig = _endpoints(endpoint_path)
    inputs = {config_path: config_sig, endpoint_path: endpoint_sig}
    path = Path(config["general"]["db"]).resolve()
    wal = Path(str(path) + "-wal")
    has_wal = wal.exists() and wal.stat().st_size > 0
    if not apply or not has_wal:
        db = Manifest(path, readonly=True)
        try:
            rows = _plan(db.conn, config, endpoints)
            if previous_rclone_config is not None and any(row["action"] == "migrate" for row in rows):
                _proof(previous_rclone_config, config, endpoints, rows, inputs)
            _check_inputs(inputs)
            if not apply or not any(row["action"] == "migrate" for row in rows):
                return _result(rows, apply)
        finally:
            db.close()
    if previous_rclone_config is None and not has_wal:
        raise ConfigError("实际迁移必须提供 --previous-rclone-config 升级前的 rclone.conf；旧指纹无法证明账号未变")
    with RunLock(config["general"]["lock"], config["general"]["stale_lock_seconds"]):
        guard = os.open(str(path) + ".guard", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        conn = None
        try:
            if not stat.S_ISREG(os.fstat(guard).st_mode):
                raise ScannerError("账本保护文件不是普通文件")
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LockBusy()
            _check_inputs(inputs)
            conn = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=rw", uri=True, timeout=0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ScannerError("账本完整性检查失败，未迁移")
            rows = _plan(conn, config, endpoints)
            if not any(row["action"] == "migrate" for row in rows):
                return _result(rows, apply)
            _proof(previous_rclone_config, config, endpoints, rows, inputs)
            before, counts = _state(conn)
            _check_inputs(inputs)
            backup = _backup(conn, path)
            changed = apply_rewrites(conn, rows)
            after, _ = _state(conn)
            if before != after or any(row["action"] == "migrate" for row in _plan(conn, config, endpoints)):
                raise ScannerError("迁移前后账本不变量检查失败，事务已回滚；一致备份已保留")
            _check_inputs(inputs)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ScannerError("迁移后外键检查失败，事务未提交")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return _result(rows, apply, backup, changed, counts)
        finally:
            try:
                if conn is not None:
                    try:
                        conn.rollback()
                    finally:
                        conn.close()
            finally:
                os.close(guard)


def migrate(config_path, apply=False, previous_rclone_config=None, db_path=None):
    try:
        return _migrate(config_path, apply, previous_rclone_config, db_path)
    except ScannerError:
        raise
    except (OSError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
        raise ScannerError("迁移遇到本地文件或账本错误；请保留备份并重新干跑核对提交状态") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅为未更换端点/账号的旧账本迁移指纹，保留原有备份证据")
    parser.add_argument("-c", "--config", required=True)
    parser.add_argument("--db", help="覆盖账本路径，仍校验其不与源和凭据重叠")
    parser.add_argument("--apply", action="store_true", help="实际迁移；默认严格只读干跑")
    parser.add_argument("--previous-rclone-config", help="独立保存的升级前 rclone.conf，用于验证端点和账号未变")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    old_umask = os.umask(0o077)
    try:
        try:
            result = migrate(args.config, args.apply, args.previous_rclone_config, args.db)
        except ScannerError as exc:
            result = {"exit_code": exc.code, "status": "failed", "error": str(exc)}
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyboardInterrupt):
            result = {"exit_code": 4, "status": "failed",
                      "error": "迁移遇到本地文件、账本或中断错误；请保留备份并重新干跑核对提交状态"}
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif result.get("error"):
            print(result["error"])
        else:
            for row in result["mappings"]:
                print("%s/%s: %s (%d fingerprint cells)" %
                      (row["dest"], row["source"], row["action"], sum(row["counts"].values())))
            print(result["note"])
            if result["backup"]:
                print("一致备份: " + result["backup"])
        return result["exit_code"]
    finally:
        os.umask(old_umask)
