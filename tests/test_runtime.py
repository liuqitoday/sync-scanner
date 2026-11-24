"""Run artifacts must survive rapid retries and log retention."""

from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest import mock

from sync_scanner.runtime import RunArtifacts, RunLock


class RunArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "logs"

    def test_identical_timestamps_create_distinct_run_directories(self):
        with mock.patch("sync_scanner.runtime.time.strftime", return_value="20261123-020000"), \
                mock.patch("sync_scanner.runtime.time.time_ns", return_value=123456789):
            first = RunArtifacts(self.directory, 30)
            second = RunArtifacts(self.directory, 30)
        self.assertNotEqual(first.run_dir, second.run_dir)
        self.assertTrue(first.run_dir.is_dir())
        self.assertTrue(second.run_dir.is_dir())

    def test_keep_one_preserves_current_run_and_protected_recovery_logs(self):
        first = RunArtifacts(self.directory, 1)
        first.write_summary({"command": "run", "status": "ok", "exit_code": 0})
        protected_log = first.path("attempt.jsonl")
        Path(protected_log).write_text("pending recovery", encoding="utf-8")
        second = RunArtifacts(self.directory, 1, [protected_log])
        second.write_summary({"command": "run", "status": "paused", "exit_code": 5})
        self.assertTrue(first.run_dir.is_dir())
        self.assertTrue(second.run_dir.is_dir())
        third = RunArtifacts(self.directory, 1, [protected_log])
        third.write_summary({"command": "plan", "status": "ok", "exit_code": 0})
        self.assertTrue(Path(protected_log).is_file())
        self.assertFalse(second.run_dir.exists())
        self.assertTrue((third.run_dir / "summary.json").is_file())

    def test_log_failure_does_not_publish_successful_summary(self):
        artifacts = RunArtifacts(self.directory, 30)
        Path(artifacts.path("run.log")).mkdir()
        with self.assertRaises(OSError):
            artifacts.write_summary({"command": "run", "status": "ok", "exit_code": 0})
        self.assertFalse(Path(artifacts.path("summary.json")).exists())


class RunLockTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "process.lock"

    def test_metadata_write_failure_releases_acquired_lock(self):
        lock = RunLock(self.path)
        with mock.patch("sync_scanner.runtime.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                lock.__enter__()
        self.assertIsNone(lock.file)
        with RunLock(self.path):
            pass

    def test_cleanup_failure_still_releases_lock(self):
        lock = RunLock(self.path)
        lock.__enter__()
        original = lock.file
        wrapped = mock.Mock(wraps=original)
        wrapped.truncate.side_effect = OSError("cleanup failure")
        lock.file = wrapped
        with self.assertRaises(OSError):
            lock.__exit__(None, None, None)
        self.assertTrue(original.closed)
        self.assertIsNone(lock.file)
        with RunLock(self.path):
            pass

    def test_invalid_or_huge_stale_metadata_is_bounded_and_recoverable(self):
        self.path.write_bytes(b"\xff" + b"x" * 65536)
        with RunLock(self.path) as lock:
            self.assertTrue(lock.recovered)
            self.assertIn("不完整", lock.recovery_reason)
            self.assertLess(self.path.stat().st_size, 4096)
            self.assertEqual(json.loads(self.path.read_text())["pid"], os.getpid())


if __name__ == "__main__":
    unittest.main()
