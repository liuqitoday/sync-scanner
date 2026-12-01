"""Retry timing, durable limits and safety gates with a controllable clock."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import unittest
from unittest import mock

try:
    import test_workflows as workflows
except ImportError:  # allow `python -m unittest tests.test_retry`
    from tests import test_workflows as workflows
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import ConfigError
from sync_scanner.diagnostics import classify_error
from sync_scanner import scanner
from sync_scanner.service import Service
from sync_scanner.transfer import begin_batch


class Clock:
    def __init__(self):
        self.wall = 1795399200.0
        self.elapsed = 0.0
        self.waits = []
        self.on_sleep = None

    def time(self):
        return self.wall

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.wall += seconds
        self.elapsed += seconds
        if self.on_sleep:
            self.on_sleep()


class RetryTests(unittest.TestCase):
    setUp = workflows.WorkflowTests.setUp
    tearDown = workflows.WorkflowTests.tearDown
    artifacts = workflows.WorkflowTests.artifacts
    adopt = workflows.WorkflowTests.adopt
    change = workflows.WorkflowTests.change
    copies = workflows.WorkflowTests.copies

    def enable(self, **options):
        self.clock = Clock()
        self.config["retry"].update(enabled=True, max_attempts=4, initial_delay="1s", max_delay="20s", jitter=0)
        self.config["retry"].update(options)
        self.service = Service(self.config, self.db, self.transport, self.artifacts(), self.clock)

    def run_upload(self, destinations=None, **overrides):
        self.service.artifacts = self.artifacts()
        return self.service.run(destinations or self.destinations, self.db.start_run("run"), self.clock.monotonic(), **overrides)

    def test_exponential_delays_and_max_attempts_stop_across_restart(self):
        self.enable()
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        times = []
        original = self.transport.copy

        def copy(*args):
            if args[1]["name"] == "one":
                times.append(self.clock.monotonic())
            return original(*args)
        self.transport.copy = copy
        result = self.run_upload()
        self.assertEqual(times, [0, 1, 3, 7])
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["destinations"]["one"]["retry_stopped"], 1)
        self.assertEqual(result["destinations"]["two"]["uploaded"], 1)
        self.db.close()
        self.db = Manifest(self.config["general"]["db"])
        self.service = Service(self.config, self.db, self.transport, self.artifacts(), self.clock)
        self.clock.wall += 86400
        self.run_upload()
        self.assertEqual(len(times), 4)

    def test_status_uses_the_injected_retry_clock(self):
        self.enable()
        self.service.retry.destination_failed(self.destinations[0], {"kind": "transient", "reason": "HTTP 429"})
        status = self.service.status(self.destinations)
        self.assertEqual(status["destinations"]["one"]["retry_destination"]["state"], "waiting")
        self.assertEqual(status["destinations"]["two"]["retry_destination"]["state"], "ready")

    def test_partial_success_retries_only_failed_file(self):
        self.enable()
        self.adopt()
        (self.local / "a").write_bytes(b"a")
        (self.local / "b").write_bytes(b"b")
        self.transport.fail_paths.add("b")
        self.clock.on_sleep = self.transport.fail_paths.clear
        result = self.run_upload()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual([c[2] for c in self.copies() if c[1] == "one"], [["a", "b"], ["b"]])
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM retry_file").fetchone()[0], 0)

    def test_unreadable_subtree_during_retry_does_not_report_success(self):
        self.enable()
        (self.local / "blocked").mkdir()
        (self.local / "blocked/kept.txt").write_bytes(b"keep")
        for root in self.transport.roots.values():
            (root / "photos/blocked").mkdir()
            (root / "photos/blocked/kept.txt").write_bytes(b"keep")
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        unreadable = [False]
        original_open = scanner._open_relative_directory

        def directory_open(root_fd, relative):
            if unreadable[0] and relative == "blocked":
                raise PermissionError("permission revoked while waiting")
            return original_open(root_fd, relative)

        def during_wait():
            self.transport.fail_destinations.clear()
            unreadable[0] = True

        self.clock.on_sleep = during_wait
        with mock.patch.object(scanner, "_open_relative_directory", side_effect=directory_open):
            result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 1, result)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 1)
        self.assertEqual(result["sources"]["photos"]["errors"], 1)
        self.assertTrue(any("blocked" in warning for warning in result["warnings"]))
        self.assertEqual(self.db.conn.execute(
            "SELECT present FROM file WHERE rel_path='blocked/kept.txt'").fetchone()[0], 1)

    def test_persistent_cooldown_manual_run_and_disabled_policy_cannot_bypass(self):
        self.enable(wait_in_run=False)
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        self.run_upload()
        before = len(self.copies())
        self.service.retry.policy["enabled"] = False
        self.run_upload()
        self.assertEqual(len(self.copies()), before)
        plan = self.service.plan(self.destinations)
        self.assertEqual(plan["destinations"]["one"]["retry_waiting"], 1)
        self.assertTrue(self.service.status(self.destinations)["destinations"]["one"]["retry_files"])

    def test_destination_cooldown_does_not_mark_unrelated_pending_files(self):
        self.enable(wait_in_run=False)
        self.adopt()
        for name in ("a", "bad", "z"):
            (self.local / name).write_bytes(b"x")
        self.transport.fail_destinations.add("one")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            if args[1]["name"] == "one":
                result.failure = classify_error("503 Service Unavailable")
            return result
        self.transport.copy = copy
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 1, result)
        plan = self.service.plan(self.destinations[:1], limit=20)["destinations"]["one"]
        self.assertEqual((plan["ready"], plan["retry_waiting"], plan["retry_stopped"]),
                         (1, 2, 0), plan)
        self.assertEqual([item["path"] for item in plan["retry_files"]], ["a", "bad"])
        status = self.service.status(self.destinations[:1])["destinations"]["one"]
        self.assertEqual((status["ready"], status["retry_waiting"]), (1, 2), status)

    def test_exhaustion_is_not_cleared_by_disabling_or_raising_limit(self):
        self.enable(max_attempts=1)
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        self.run_upload(self.destinations[:1])
        self.service.retry.policy.update(enabled=False, max_attempts=100)
        self.clock.wall += 86400
        self.run_upload(self.destinations[:1])
        self.assertEqual(len(self.copies()), 1)

    def test_retry_traffic_consumes_original_budget(self):
        self.enable()
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        self.transport.bytes_override = 4
        result = self.run_upload(self.destinations[:1], max_transfer="10B")
        self.assertEqual(result["exit_code"], 8)
        self.assertEqual(result["destinations"]["one"]["bytes"], 4)
        self.assertEqual(len(self.copies()), 1)

    def test_permanent_auth_failure_pauses_destination_before_next_batch(self):
        self.enable()
        self.adopt()
        for i in range(6):
            (self.local / str(i)).write_bytes(b"x")
        self.transport.fail_destinations.add("one")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            if args[1]["name"] == "one":
                result.failure = classify_error("401 Unauthorized")
            return result
        self.transport.copy = copy
        result = self.run_upload()
        self.assertEqual(len([c for c in self.copies() if c[1] == "one"]), 1)
        self.assertEqual(result["destinations"]["one"]["retry_stopped"], 6)
        self.assertEqual(result["destinations"]["two"]["uploaded"], 6)
        self.assertFalse(self.clock.waits)
        status = self.service.status(self.destinations)["destinations"]
        self.assertEqual(status["one"]["retry_stopped"], 6)
        self.assertEqual(status["one"]["ready"], 0)
        self.assertIsNone(status["one"]["next_retry_at"])
        self.assertEqual(len(status["one"]["retry_files"]), 6)
        self.assertEqual(status["two"]["retry_stopped"], 0)

    def test_http_500_is_file_scoped_when_other_files_succeed(self):
        self.enable(wait_in_run=False)
        self.adopt()
        (self.local / "a").write_bytes(b"a")
        (self.local / "b").write_bytes(b"b")
        self.transport.fail_paths.add("b")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            # The per-file failure is what matters here; the batch itself
            # must not be treated as a destination-level failure.
            result.failure = None
            result.failures = {"b": classify_error(
                "Failed to copy: unchunked simple update failed: Internal Server Error: 500 Internal Server Error")}
            return result
        self.transport.copy = copy
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["destinations"]["one"]["failed"], 1)
        self.assertEqual(result["destinations"]["one"]["retry_destination"]["state"], "ready")

    def test_recovered_low_level_error_does_not_pause_successful_destination(self):
        self.enable()
        self.adopt()
        for i in range(6):
            (self.local / str(i)).write_bytes(b"x")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            result.failure = classify_error("503 Service Unavailable")
            return result
        self.transport.copy = copy
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["destinations"]["one"]["uploaded"], 6)
        self.assertEqual(result["destinations"]["one"]["retry_destination"]["state"], "ready")
        self.assertFalse(self.clock.waits)

    def test_file_limit_does_not_block_other_files_and_new_version_can_retry(self):
        self.enable(max_attempts=2)
        self.adopt()
        for i in range(3):
            (self.local / str(i)).write_bytes(b"x")
        self.transport.fail_paths.add("0")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            if result.returncode:
                result.failures = {"0": classify_error("413 Request Entity Too Large")}
            return result
        self.transport.copy = copy
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["destinations"]["one"]["uploaded"], 2)
        self.assertEqual(result["destinations"]["one"]["retry_stopped"], 1)
        self.transport.fail_paths.clear()
        (self.local / "0").write_bytes(b"different version")
        self.assertEqual(self.run_upload(self.destinations[:1])["exit_code"], 0)

    def test_retry_after_is_honored_and_deadline_does_not_sleep(self):
        self.enable()
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        original = self.transport.copy

        def copy(*args):
            result = original(*args)
            result.failure = classify_error("429 Too Many Requests\nRetry-After: 120")
            return result
        self.transport.copy = copy
        result = self.run_upload(self.destinations[:1], max_duration="10s")
        self.assertEqual(result["exit_code"], 8)
        self.assertEqual(self.service.retry.destination_state(self.destinations[0])["next_retry_at"], self.clock.time() + 120)
        self.assertEqual(self.clock.waits, [])

    def test_byte_cutoff_does_not_consume_retry_failure_limit(self):
        self.enable()
        self.adopt()
        self.change()
        self.transport.result_code = 8
        self.transport.fail_destinations.add("one")
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 8)
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM retry_file").fetchone()[0], 0)
        self.assertFalse(self.clock.waits)

    def test_local_mutation_during_upload_is_not_retried_in_same_run(self):
        self.enable()
        self.adopt()
        self.change()
        self.transport.after_copy = lambda path: path.write_bytes(b"changed during upload")
        self.assertEqual(self.run_upload(self.destinations[:1])["exit_code"], 1)
        self.assertEqual(len(self.copies()), 1)
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM retry_file").fetchone()[0], 0)

    def test_anomaly_during_wait_stops_retry_and_reset_does_not_clear_guard(self):
        self.enable()
        self.config["change_guard"].update(enabled=True, max_affected_files=1)
        self.service = Service(self.config, self.db, self.transport, self.artifacts(), self.clock)
        self.adopt()
        (self.local / "new").write_bytes(b"new")
        self.transport.fail_destinations.add("one")

        def damage():
            self.change()
            self.service.change_guard.policy["max_affected_files"] = 0
        self.clock.on_sleep = damage
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 5)
        self.assertEqual(len(self.copies()), 1)
        self.service.retry.reset(self.destinations[:1])
        self.assertIsNotNone(self.service.change_guard.hold())

    def test_midnight_stops_retry_and_caps_upload_duration(self):
        self.enable()
        self.config["rotation"].update(enabled=True, utc_offset="+08:00", start_date="2026-11-23")
        self.clock.wall = datetime.fromisoformat("2026-11-23T23:59:59.500000+08:00").timestamp()
        self.adopt()
        self.change()
        self.transport.fail_destinations.add("one")
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 8)
        self.assertLessEqual(self.copies()[0][4], 0.5)
        self.assertFalse(self.clock.waits)

    def test_scan_crossing_midnight_cannot_upload_yesterdays_destination(self):
        self.enable()
        self.config["rotation"].update(enabled=True, utc_offset="+08:00", start_date="2026-11-23")
        self.clock.wall = datetime.fromisoformat("2026-11-23T23:59:59.500000+08:00").timestamp()
        self.adopt()
        self.change()
        original = self.service.observe

        def slow_scan(destinations):
            stats = original(destinations)
            self.clock.wall += 1
            self.clock.elapsed += 1
            return stats
        self.service.observe = slow_scan
        result = self.run_upload(self.destinations[:1])
        self.assertEqual(result["exit_code"], 8)
        self.assertFalse(self.copies())
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM retry_file").fetchone()[0], 0)

    def test_crash_reservation_survives_recovery_and_replay_clears_success(self):
        self.enable(max_attempts=1)
        self.adopt()
        self.change()
        self.service.observe(self.destinations)
        self.db.persist_observation(self.config["sources"])
        dest, source = self.destinations[0], self.config["sources"][0]
        sig = fingerprint(self.config, source, dest, dest["maps"][0])
        rows = list(self.db.candidates(source, dest, sig))
        log = self.base / "crash.jsonl"
        begin_batch(self.service, self.db.start_run("run"), source, dest, sig, rows, str(log))
        self.service.recover()
        self.assertEqual(self.run_upload(self.destinations[:1])["exit_code"], 1)
        self.assertFalse(self.copies())
        before = [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload")]
        self.service.retry.reset(self.destinations[:1])
        self.assertEqual(before, [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload")])
        self.assertEqual(self.run_upload(self.destinations[:1])["exit_code"], 0)

    def test_schema_two_readonly_and_migration_preserve_baseline_and_uploads(self):
        self.enable()
        self.adopt()
        before = [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload")]
        self.db.conn.executescript("DROP TABLE retry_file; DROP TABLE retry_destination; PRAGMA user_version=2;")
        self.db.close()
        path = Path(self.config["general"]["db"])
        original = hashlib.sha256(path.read_bytes()).digest()
        readonly = Manifest(path, readonly=True)
        try:
            self.assertEqual(Service(self.config, readonly).plan(self.destinations)["exit_code"], 0)
        finally:
            readonly.close()
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), original)
        self.db = Manifest(path)
        self.assertEqual(self.db.schema_version, 3)
        self.assertEqual(before, [tuple(r) for r in self.db.conn.execute("SELECT * FROM upload")])

    def test_retry_config_rejects_invalid_limits(self):
        path = self.base / "config.json"
        raw = json.loads(path.read_text())
        for change in ({"max_attempts": 0}, {"max_attempts": True}, {"max_attempts": 101},
                       {"jitter": float("nan")}, {"multiplier": float("inf")}, {"initial_delay": "0s"},
                       {"initial_delay": "2h", "max_delay": "1h"}, {"wait_in_run": "yes"}, {"typo": 1}):
            raw["retry"] = change
            path.write_text(json.dumps(raw))
            with self.subTest(change=change), self.assertRaises(ConfigError):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
