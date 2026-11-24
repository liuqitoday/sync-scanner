"""Read-only access to Cloud Sync's own per-file index.

Cloud Sync keeps a complete local index for every session in
``<dir>/session/<id>/event-db.sqlite``.  Its ``event_info`` table records the
local path, size and mtime together with the size Cloud Sync last saw on the
remote, which is exactly what an upload-only adoption needs.  Nothing here
contacts a remote or writes to the Cloud Sync directory.
"""

import os
import shutil
import sqlite3
import stat
import tempfile

from .errors import ScannerError


def _signature(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)


def _database_files(source):
    result = {}
    for suffix in ("", "-wal", "-journal"):
        path = source + suffix
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            if suffix:
                result[suffix] = None
                continue
            raise ScannerError("Cloud Sync 索引不存在: %s" % source)
        if not stat.S_ISREG(metadata.st_mode):
            raise ScannerError("Cloud Sync 索引及日志必须是普通文件，不能是符号链接")
        result[suffix] = _signature(metadata)
    return result


def _copy_file(source, target, expected):
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or _signature(metadata) != expected:
            raise ScannerError("Cloud Sync 索引在复制期间发生变化；请停止 Cloud Sync 后重试接管")
        output = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(output, "wb") as copied:
            # Read only the initial size: a growing live WAL must not keep the
            # copy busy or silently mix files from different checkpoints.
            remaining = metadata.st_size
            while remaining:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    raise ScannerError("Cloud Sync 索引在复制期间被截断；请停止 Cloud Sync 后重试接管")
                copied.write(block)
                remaining -= len(block)
        if _signature(os.fstat(stream.fileno())) != expected:
            raise ScannerError("Cloud Sync 索引在复制期间发生变化；请停止 Cloud Sync 后重试接管")


def _active_journal(source, expected):
    if not expected or not expected[2]:
        return False
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if _signature(os.fstat(stream.fileno())) != expected:
            raise ScannerError("Cloud Sync 索引在复制期间发生变化；请停止 Cloud Sync 后重试接管")
        # PERSIST mode leaves an inactive journal with a zeroed header.
        return bool(stream.read(8).strip(b"\x00"))


def _copy_database(directory, name, target):
    """Copy an unchanged database and WAL without touching the source index.

    Copying a main database and a WAL from different checkpoint generations
    can produce an internally valid, but stale, index. Check all persistent
    file identities before and after copying and fail closed on changes.
    The shared-memory file is rebuilt by SQLite in the private copy.
    """
    source = os.path.join(directory, name)
    try:
        before = _database_files(source)
        if _active_journal(source + "-journal", before["-journal"]):
            raise ScannerError("Cloud Sync 索引存在活动事务日志；请停止 Cloud Sync 后重试接管")
        _copy_file(source, target, before[""])
        if before["-wal"]:
            _copy_file(source + "-wal", target + "-wal", before["-wal"])
        if _database_files(source) != before:
            raise ScannerError("Cloud Sync 索引在复制期间发生变化；请停止 Cloud Sync 后重试接管")
    except OSError as exc:
        raise ScannerError("无法只读复制 Cloud Sync 索引；请检查路径权限并停止 Cloud Sync 后重试") from exc


def _connect(path):
    # The copy lives in a private temporary directory, so a normal connection
    # is used: opening a WAL database strictly read-only can still require a
    # writable shared-memory file.
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def locate_session(cloudsync_dir, source_root, remote_base):
    """Return the session id whose source root and remote base match exactly."""
    directory = os.path.join(cloudsync_dir, "db")
    temporary = tempfile.mkdtemp(prefix="sync-scanner-cs-")
    try:
        target = os.path.join(temporary, "config.sqlite")
        _copy_database(directory, "config.sqlite", target)
        connection = _connect(target)
        try:
            rows = connection.execute(
                """SELECT id,share_name,server_folder_path FROM session_table
                   WHERE removed_time IS NULL AND server_folder_path=?""",
                (remote_base,)).fetchall()
        finally:
            connection.close()
    except sqlite3.DatabaseError as exc:
        raise ScannerError("Cloud Sync 会话索引损坏或结构不兼容，未完成接管") from exc
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    share_name = os.path.basename(source_root.rstrip("/"))
    matches = [row["id"] for row in rows if row["share_name"] == share_name]
    if not matches:
        raise ScannerError(
            "找不到匹配的 Cloud Sync 会话: source=%s remote_base=%s" % (share_name, remote_base))
    if len(matches) > 1:
        raise ScannerError(
            "匹配到多个 Cloud Sync 会话 %s；请用 --cloudsync-session 指定" % (matches,))
    return _index_integer(matches[0], "会话编号")


def _index_integer(value, label, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= 9223372036854775807:
        raise ScannerError("Cloud Sync 索引含无效的 %s，未完成接管" % label)
    return value


def iter_entries(cloudsync_dir, session_id):
    """Yield ``(rel_path, local_mtime, local_size, remote_size)`` for files.

    Only regular files that Cloud Sync still regards as present are returned.
    Paths are converted from Cloud Sync's leading-slash form to the manifest's
    relative form.
    """
    session_id = _index_integer(session_id, "会话编号")
    directory = os.path.join(cloudsync_dir, "session", str(session_id))
    temporary = tempfile.mkdtemp(prefix="sync-scanner-cs-")
    try:
        target = os.path.join(temporary, "event-db.sqlite")
        _copy_database(directory, "event-db.sqlite", target)
        connection = _connect(target)
        try:
            cursor = connection.execute(
                """SELECT path,local_mtime,local_file_size,file_size FROM event_info
                   WHERE file_type=0 AND is_exist=1""")
            for row in cursor:
                path = row["path"]
                if not isinstance(path, str) or not path.startswith("/"):
                    raise ScannerError("Cloud Sync 索引含无效路径: %r" % (path,))
                rel_path = path[1:]
                if not rel_path:
                    continue
                yield (rel_path, _index_integer(row["local_mtime"], "本地 mtime", -9223372036854775808),
                       _index_integer(row["local_file_size"], "本地文件大小"),
                       _index_integer(row["file_size"], "远端文件大小"))
        finally:
            connection.close()
    except sqlite3.DatabaseError as exc:
        raise ScannerError("Cloud Sync 文件索引损坏或结构不兼容，未完成接管") from exc
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
