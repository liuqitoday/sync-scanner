"""Process locks and private, bounded run artifacts."""

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path

from .errors import LockBusy


RUN_DIR_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]+-[A-Za-z0-9_-]+$")
RCLONE_LOG_RE = re.compile(r"^[0-9]{6}\.rclone\.jsonl$")


def atomic_write(path, content):
    """Publish a complete private file, never truncate a reader's open file."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class RunLock:
    def __init__(self, path, stale_lock_seconds=21600):
        self.path = Path(path)
        self.file = None
        self.recovered = False
        self.stale_lock_seconds = stale_lock_seconds
        self.recovery_reason = "无内核锁的残留锁文件"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = open(str(self.path), "a+", encoding="utf-8", errors="replace")
        try:
            try:
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LockBusy()
            self.file.seek(0)
            previous = self.file.read(4096).strip()
            self.recovered = bool(previous)
            if previous:
                try:
                    metadata = json.loads(previous)
                    age = time.time() - float(metadata["started_at"])
                    if age > self.stale_lock_seconds:
                        self.recovery_reason = "超过 stale_lock_seconds 且无内核锁的残留文件"
                except (ValueError, TypeError, KeyError, OverflowError):
                    self.recovery_reason = "元数据不完整且无内核锁的残留文件"
            self.file.seek(0)
            self.file.truncate()
            json.dump({"pid": os.getpid(), "started_at": time.time()}, self.file)
            self.file.flush()
            os.fsync(self.file.fileno())
        except BaseException:
            # __exit__ is never called when __enter__ fails, including a full
            # filesystem or interruption while publishing the lock metadata.
            try:
                self.file.close()
            finally:
                self.file = None
            raise
        return self

    @property
    def fd(self):
        return self.file.fileno()

    def __exit__(self, *args):
        # Do not unlink a flock inode: another process may already have opened it.
        try:
            self.file.seek(0)
            self.file.truncate()
            self.file.flush()
        finally:
            # close, not LOCK_UN: a surviving rclone inherits this flock after SIGKILL.
            try:
                self.file.close()
            finally:
                self.file = None


class RunArtifacts:
    def __init__(self, directory, keep, protected=()):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.protected = {str(Path(p).parent) for p in protected}
        prefix = time.strftime("%Y%m%d-%H%M%S") + "-%d-" % os.getpid()
        self.run_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(self.directory)))
        (self.run_dir / ".sync-scanner-run").touch(mode=0o600)
        self._rotate(keep)

    def _rotate(self, keep):
        # Only remove our own flat directories; never follow user-created links.
        entries = sorted((p for p in self.directory.iterdir()
                          if p != self.run_dir and p.is_dir() and not p.is_symlink()
                          and ((p / "summary.json").is_file() or (p / ".sync-scanner-run").is_file())),
                         key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        for old in entries[max(0, keep - 1):]:
            if str(old) in self.protected:
                continue
            children = list(old.iterdir())
            if any(p.is_dir() for p in children):
                continue
            for child in children:
                child.unlink()
            old.rmdir()

    def path(self, name):
        return str(self.run_dir / name)

    def progress(self, phase, **values):
        # Only phase/batch boundaries write; rclone already supplies its own
        # bounded-read live stats. Monitoring failures cannot stop a backup.
        if not hasattr(self, "activity"):
            self.activity = {"started_at": time.time(), "pid": os.getpid()}
        self.activity.update(values, phase=phase, updated_at=time.time())
        try:
            atomic_write(self.path("activity.json"), json.dumps(self.activity, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass

    def write_summary(self, result):
        with open(self.path("run.log"), "a", encoding="utf-8") as stream:
            stream.write("%s: status=%s exit=%s\n" %
                         (result.get("command"), result.get("status"), result.get("exit_code")))
            if result.get("outcome"):
                stream.write("outcome=%s severity=%s exit_policy=%s process_exit=%s\n" %
                             (result["outcome"], result["severity"], result["exit_policy"], result["process_exit_code"]))
            for name, dest in result.get("destinations", {}).items():
                stream.write("%s planned=%s uploaded=%s failed=%s bytes=%s retry_waiting=%s retry_stopped=%s next_retry_at=%s\n" %
                             (name, dest.get("planned", 0), dest.get("uploaded", 0),
                              dest.get("failed", 0), dest.get("bytes", 0), dest.get("retry_waiting", 0),
                              dest.get("retry_stopped", 0), dest.get("next_retry_at")))
            for reason in result.get("change_guard", {}).get("reasons", []):
                stream.write("PAUSED: %s\n" % reason)
            for warning in result.get("warnings", []):
                stream.write("WARNING: %s\n" % warning)
        # Publish completion after all log writes succeed. A failed run.log
        # must not leave a successful summary while the ledger reports failure.
        atomic_write(self.path("summary.json"), (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        self.progress("finished", status=result.get("status"), exit_code=result.get("exit_code"))
