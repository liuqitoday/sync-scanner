"""Public CLI errors and preview behavior, without reaching any real remote."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import hashlib
import contextlib
import io
import sqlite3
import time
from unittest import mock

from sync_scanner.cli import execute, main, parser
from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint
from sync_scanner.errors import ConfigError
from sync_scanner.preflight import doctor
from sync_scanner.runtime import RunLock


class CLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "file.txt").write_bytes(b"content")
        self.conf = self.base / "rclone.conf"
        self.conf.write_text("[test]\ntype = webdav\nurl = http://127.0.0.1:1\n")
        self.conf.chmod(0o600)
        self.config_path = self.base / "config.json"
        self.config = {"general": {"db": str(self.base / "state.db"), "log_dir": str(self.base / "logs"),
                                    "lock": str(self.base / "lock"), "rclone": sys.executable,
                                    "rclone_config": str(self.conf)},
                       "sources": [{"name": "local", "root": str(self.source)}],
                       "destinations": [{"name": "test", "remote": "test", "maps": [{"source": "local", "remote_base": "/backup"}]}]}
        self.save()
        self.environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONDONTWRITEBYTECODE="1")

    def save(self):
        self.config_path.write_text(json.dumps(self.config))

    def cli(self, *args, code=0, config_before=True):
        options = ["-c", str(self.config_path)]
        command = list(args)
        argv = options + command if config_before else command + options
        result = subprocess.run([sys.executable, "-B", "-m", "sync_scanner"] + argv + ["--json"],
                                env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["exit_code"], code)
        return data

    def legacy_ledger(self):
        self.conf.write_text(self.conf.read_text() + "user=existing-fixture-account\n")
        config = load_config(self.config_path)
        source, destination = config["sources"][0], config["destinations"][0]
        legacy = fingerprint(config, source, destination, destination["maps"][0], legacy=True)
        current = fingerprint(config, source, destination, destination["maps"][0])
        self.assertNotEqual(legacy, current)
        database = Manifest(config["general"]["db"], create=True)
        try:
            database.sync_config(config)
            sid, _ = database.ids(source["name"], destination["name"])
            info = (self.source / "file.txt").stat()
            with database.conn:
                database.conn.execute("""INSERT INTO file(source_id,rel_path,size,mtime_ns,inode,first_seen,last_seen,present)
                  VALUES(?,'file.txt',?,?,?,1,1,1)""", (sid, info.st_size, info.st_mtime_ns, info.st_ino))
                file_id = database.conn.execute("SELECT id FROM file").fetchone()[0]
                for dest in config["destinations"]:
                    _, did = database.ids(source["name"], dest["name"])
                    old = fingerprint(config, source, dest, dest["maps"][0], legacy=True)
                    database.conn.execute("UPDATE source_dest SET fingerprint=?,parity_at=100,adopted_at=200 WHERE source_id=? AND dest_id=?",
                                          (old, sid, did))
                    database.mark_ok(file_id, did, old, info.st_size, info.st_mtime_ns)
        finally:
            database.close()
        return legacy, current

    def ledger_state(self):
        database = Manifest(self.config["general"]["db"], readonly=True)
        try:
            return {table: [tuple(row) for row in database.conn.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                    for table in ("source", "destination", "source_dest", "file", "upload", "run", "run_dest",
                                  "batch", "batch_item", "guard_baseline", "guard_file", "guard_hold",
                                  "retry_file", "retry_destination")}
        finally:
            database.close()

    def test_config_supported_before_and_after_every_command(self):
        self.cli("init", config_before=False)
        plan = self.cli("plan", config_before=True)
        self.assertEqual(plan["destinations"]["test"]["planned"], 1)
        self.assertTrue(plan["destinations"]["test"]["blocked"])
        self.cli("scan", config_before=False)
        status = self.cli("status", config_before=False)
        self.assertEqual(status["last_run"]["command"], "scan")

    def test_plan_without_manifest_creates_no_artifacts(self):
        before = sorted(p.relative_to(self.base).as_posix() for p in self.base.rglob("*"))
        self.cli("plan", code=4)
        self.assertEqual(sorted(p.relative_to(self.base).as_posix() for p in self.base.rglob("*")), before)

    def test_dry_run_and_top_level_plan_are_equivalent(self):
        self.cli("init")
        expected = self.cli("plan")["destinations"]
        self.assertEqual(self.cli("run", "--dry-run")["destinations"], expected)
        self.assertEqual(self.cli("--plan")["destinations"], expected)

    def test_unknown_configuration_is_code_two_before_state_creation(self):
        self.config["general"]["max_tranfer"] = "1G"
        self.save()
        self.cli("init", code=2)
        self.assertFalse((self.base / "state.db").exists())
        self.assertFalse((self.base / "logs").exists())

    def test_corrupt_database_is_fatal_and_not_replaced(self):
        db = self.base / "state.db"
        db.write_bytes(b"invalid manifest")
        self.cli("init", code=4)
        self.assertEqual(db.read_bytes(), b"invalid manifest")

    def test_missing_source_and_rclone_are_fatal(self):
        self.cli("init")
        self.source.rename(self.base / "gone")
        self.cli("scan", code=4)
        self.config["general"]["rclone"] = str(self.base / "no-rclone")
        self.save()
        self.cli("run", code=4)

    def test_bad_credential_permissions_are_configuration_error(self):
        self.cli("init")
        self.conf.chmod(0o644)
        self.cli("parity", code=2)

    def test_zero_cli_budgets_are_rejected(self):
        self.cli("run", "--max-transfer", "0", code=2)
        self.cli("run", "--max-duration", "0s", code=2)
        self.assertFalse((self.base / "state.db").exists())

    def test_outcome_and_scheduler_policy_persist_through_real_run_and_retry(self):
        self.cli("init")
        from test_workflows import FakeTransport
        remote = self.base / "remote"
        (remote / "local").mkdir(parents=True)
        (remote / "local" / "file.txt").write_bytes(b"content")
        transport = FakeTransport({"test": remote})
        transport.validate = lambda: None

        def run(*options):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                process_code = main(["-c", str(self.config_path), "run", "--json"] + list(options))
            result = json.loads(output.getvalue())
            summary = json.loads((Path(result["log_dir"]) / "summary.json").read_text())
            self.assertEqual(result, summary)
            self.assertEqual(process_code, result["process_exit_code"])
            database = Manifest(self.base / "state.db", readonly=True)
            try:
                self.assertEqual(json.loads(database.last_run()["summary"]), summary)
            finally:
                database.close()
            return result

        with mock.patch("sync_scanner.cli.Rclone", return_value=transport):
            execute(parser().parse_args(["-c", str(self.config_path), "adopt", "--mode", "remote"]), time.monotonic())
            first = run("--exit-policy", "issues")
            self.assertEqual((first["outcome"], first["process_exit_code"]), ("skipped", 0))
            for name in ("a", "b", "c"):
                (self.source / name).write_bytes(b"x")
            self.config["general"]["batch_size"] = 1
            self.save()
            transport.fail_paths.add("a")
            partial = run("--max-transfer", "1B", "--exit-policy", "issues")
            self.assertEqual((partial["exit_code"], partial["status"], partial["outcome"], partial["severity"], partial["process_exit_code"]),
                             (8, "budget_exhausted", "partial", "warning", 1))
            self.assertEqual(partial["destinations"]["test"]["uploaded"], 1)
            self.assertEqual(partial["destinations"]["test"]["failed"], 1)
            transport.fail_paths.clear()
            transport.calls.clear()
            complete = run("--exit-policy", "issues")
            self.assertEqual((complete["outcome"], complete["process_exit_code"]), ("success", 0))
            copied = [path for call in transport.calls if call[0] == "copy" for path in call[2]]
            self.assertEqual(sorted(copied), ["a", "c"])
            transport.calls.clear()
            self.assertEqual(run()["outcome"], "skipped")
            self.assertEqual(transport.calls, [])

    def test_daily_wrapper_forwards_policy_and_preserves_raw_config_error(self):
        script = Path(__file__).resolve().parents[1] / "scripts/run-daily.sh"
        environment = dict(self.environment, SYNC_SCANNER_PYTHON=sys.executable)
        for policy, process_code in (("native", 2), ("off", 2), ("failure", 2), ("issues", 2)):
            with self.subTest(policy=policy):
                result = subprocess.run(["sh", str(script), "-c", str(self.base / "absent.json"),
                                         "--exit-policy", policy, "--json"], env=environment,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, process_code, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual((data["exit_code"], data["process_exit_code"], data["outcome"], data["severity"]),
                                 (2, process_code, "failed", "error"))

    def test_policy_cannot_hide_dry_run_or_parser_errors(self):
        self.cli("init")
        self.cli("run", "--dry-run", "--exit-policy", "off", code=2)
        self.cli("--plan", "run", "--exit-policy", "off", code=2)
        result = subprocess.run([sys.executable, "-m", "sync_scanner", "run", "--exit-policy", "off", "--unknown"],
                                env=self.environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)

    def test_active_lock_is_not_stolen(self):
        self.cli("init")
        with RunLock(self.base / "lock"):
            self.cli("scan", code=3)

    def test_legacy_endpoint_commands_preserve_approvals_success_and_release_locks(self):
        self.legacy_ledger()
        before = self.ledger_state()
        source_bytes = (self.source / "file.txt").read_bytes()
        commands = (("run",), ("scan",), ("init",), ("adopt", "--mode", "cloud-sync"),
                    ("adopt", "--mode", "assume"))
        for command in commands:
            with self.subTest(command=command):
                args = parser().parse_args(["-c", str(self.config_path)] + list(command))
                # The compatibility gate must run before source scanning,
                # remote validation, subprocesses or any new run artifacts.
                with mock.patch("sync_scanner.cli.require_safe_filesystem"), \
                        mock.patch("sync_scanner.cli.Rclone", side_effect=AssertionError("remote call")) as rclone, \
                        mock.patch("sync_scanner.cli.Service", side_effect=AssertionError("service before migration")) as service, \
                        mock.patch("sync_scanner.cli.RunArtifacts", side_effect=AssertionError("new run log")) as artifacts:
                    result = execute(args, time.monotonic())
                self.assertEqual(result["exit_code"], 2, result)
                self.assertIn("migrate-endpoint-fingerprint", result["error"])
                rclone.assert_not_called()
                service.assert_not_called()
                artifacts.assert_not_called()
                self.assertEqual(self.ledger_state(), before)
                self.assertEqual((self.source / "file.txt").read_bytes(), source_bytes)
                self.assertFalse((self.base / "logs").exists())
                with RunLock(self.base / "lock"):
                    database = Manifest(self.config["general"]["db"])
                    database.close()

    def test_explicit_remote_adopt_permits_legacy_rebind_and_forwards_full_inventory_mode(self):
        legacy, current = self.legacy_ledger()
        original = self.ledger_state()["upload"]
        args = parser().parse_args(["-c", str(self.config_path), "adopt", "--mode", "remote"])
        with mock.patch("sync_scanner.cli.require_safe_filesystem"), \
                mock.patch.object(Manifest, "sync_config", autospec=True, side_effect=Manifest.sync_config) as sync_config, \
                mock.patch("sync_scanner.cli.Rclone.validate") as validate, \
                mock.patch("sync_scanner.cli.Rclone._execute", side_effect=AssertionError("remote subprocess")) as remote, \
                mock.patch("sync_scanner.cli.Service.adopt", return_value={"exit_code": 0}) as adopt:
            result = execute(args, time.monotonic())
        self.assertEqual(result["exit_code"], 0, result)
        self.assertTrue(sync_config.call_args[1]["allow_legacy_rebind"])
        validate.assert_called_once()
        selected, mode, sample, directory, overrides = adopt.call_args[0]
        self.assertEqual([destination["name"] for destination in selected], ["test"])
        self.assertEqual((mode, sample, overrides), ("remote", 200, {}))
        remote.assert_not_called()
        after = self.ledger_state()
        self.assertEqual(after["upload"], original)
        # A full re-adopt rebinds the mapping but must establish its own fresh
        # parity/adopt evidence before old-account successes become trusted.
        mapping = after["source_dest"][0]
        self.assertEqual(mapping[3], current)
        self.assertIsNone(mapping[4])
        self.assertIsNone(mapping[5])
        self.assertNotEqual(mapping[3], legacy)
        with RunLock(self.base / "lock"):
            database = Manifest(self.config["general"]["db"])
            database.close()

    def test_selected_remote_adopt_preserves_other_legacy_destination_evidence(self):
        self.config["destinations"] = [
            {"name": name, "remote": "test", "maps": [{"source": "local", "remote_base": "/" + name}]}
            for name in ("A", "B", "C")]
        self.save()
        _, current = self.legacy_ledger()
        before = self.ledger_state()
        destination_ids = {row[1]: row[0] for row in before["destination"]}
        old_mappings = {row[1]: row for row in before["source_dest"]}
        args = parser().parse_args(["-c", str(self.config_path), "adopt", "--dest", "A", "--mode", "remote"])
        with mock.patch("sync_scanner.cli.require_safe_filesystem"), \
                mock.patch.object(Manifest, "sync_config", autospec=True, side_effect=Manifest.sync_config) as sync_config, \
                mock.patch("sync_scanner.cli.Rclone.validate"), \
                mock.patch("sync_scanner.cli.Rclone._execute", side_effect=AssertionError("remote subprocess")) as remote, \
                mock.patch("sync_scanner.cli.Service.adopt", return_value={"exit_code": 0}) as adopt:
            result = execute(args, time.monotonic())
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual([dest["name"] for dest in sync_config.call_args[0][1]["destinations"]], ["A"])
        self.assertTrue(sync_config.call_args[1]["allow_legacy_rebind"])
        self.assertEqual([dest["name"] for dest in adopt.call_args[0][0]], ["A"])
        self.assertEqual(adopt.call_args[0][1], "remote")
        remote.assert_not_called()
        after = self.ledger_state()
        new_mappings = {row[1]: row for row in after["source_dest"]}
        for name in ("B", "C"):
            self.assertEqual(new_mappings[destination_ids[name]], old_mappings[destination_ids[name]])
        original_a = old_mappings[destination_ids["A"]]
        self.assertEqual(new_mappings[destination_ids["A"]], original_a[:3] + (current, None, None))
        # With the real inventory step mocked, even A's old successes must
        # remain untouched until actual remote evidence establishes new ones.
        self.assertEqual(after["upload"], before["upload"])
        self.assertEqual(after["file"], before["file"])
        with RunLock(self.base / "lock"):
            database = Manifest(self.config["general"]["db"])
            database.close()

    def test_summary_failure_finalizes_ledger_and_keeps_transfer_counts(self):
        self.cli("init")
        instances = []

        def retained_manifest(*args, **kwargs):
            database = Manifest(*args, **kwargs)
            instances.append(database)
            return database

        args = parser().parse_args(["-c", str(self.config_path), "run"])
        with mock.patch("sync_scanner.cli.Manifest", side_effect=retained_manifest), \
                mock.patch("sync_scanner.cli.Rclone.validate"), \
                mock.patch("sync_scanner.cli.Service.run", return_value={
                    "exit_code": 0, "destinations": {"test": {"uploaded": 2, "bytes": 20}}}), \
                mock.patch("sync_scanner.cli.RunArtifacts.write_summary", side_effect=OSError("disk full")):
            result = execute(args, time.monotonic())
        self.assertEqual(result["exit_code"], 4)
        self.assertEqual((result["outcome"], result["severity"], result["process_exit_code"]), ("failed", "error", 4))
        self.assertEqual(result["destinations"]["test"]["uploaded"], 2)
        self.assertIn("摘要", result["error"])
        self.assertIsNone(instances[0].connection)
        database = Manifest(self.config["general"]["db"], readonly=True)
        try:
            row = database.conn.execute("SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual((row["status"], row["uploaded_count"], row["uploaded_bytes"]), ("failed", 2, 20))
            self.assertIsNotNone(row["finished_at"])
        finally:
            database.close()
        activity = json.loads((Path(result["log_dir"]) / "activity.json").read_text())
        self.assertEqual((activity["phase"], activity["status"]), ("finished", "failed"))

    def test_finish_commit_failure_always_closes_manifest(self):
        self.cli("init")
        instances = []

        def retained_manifest(*args, **kwargs):
            database = Manifest(*args, **kwargs)
            instances.append(database)
            return database

        args = parser().parse_args(["-c", str(self.config_path), "scan"])
        with mock.patch("sync_scanner.cli.Manifest", side_effect=retained_manifest), \
                mock.patch.object(Manifest, "finish_run", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                execute(args, time.monotonic())
        self.assertIsNone(instances[0].connection)
        self.assertIsNone(instances[0].guard)
        with RunLock(self.base / "lock"):
            database = Manifest(self.config["general"]["db"])
            database.close()

    def test_log_failure_keeps_persisted_anomaly_pause(self):
        self.config["change_guard"] = {"enabled": True}
        self.save()
        self.cli("init")
        args = parser().parse_args(["-c", str(self.config_path), "run"])
        with mock.patch("sync_scanner.cli.Rclone.validate"), \
                mock.patch("sync_scanner.cli.RunArtifacts.write_summary", side_effect=OSError("disk full")):
            result = execute(args, time.monotonic())
        self.assertEqual((result["exit_code"], result["status"]), (5, "paused"))
        self.assertTrue(self.cli("status")["change_guard"]["latched"])

    def test_retry_reset_requires_explicit_scope_and_preserves_pause(self):
        self.cli("retry-reset", code=2)
        self.assertFalse((self.base / "state.db").exists())
        self.cli("init")
        self.cli("retry-reset", "--all", "--dest", "test", code=2)
        self.assertEqual(self.cli("retry-reset", "--dest", "test")["reset_files"], 0)

    def test_cloud_sync_session_values_are_rejected_before_state_creation(self):
        before = sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*"))
        for specification in ("local", "=9", "local=", "local=0", "local=-1", "local=+9",
                              "local=1.5", "local=²", "local=９", "local=١",
                              "local=9223372036854775808", "local=" + "9" * 5000):
            with self.subTest(specification=specification[:80]):
                self.cli("adopt", "--mode", "cloud-sync", "--cloudsync-session", specification, code=2)
                self.assertEqual(sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*")), before)

    def test_cloud_sync_unknown_duplicate_and_wrong_mode_are_rejected_without_state(self):
        before = sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*"))
        cases = (("--mode", "cloud-sync", "--cloudsync-session", "unknown=9"),
                 ("--mode", "cloud-sync", "--cloudsync-session", "local=9", "--cloudsync-session", "local=10"),
                 ("--mode", "remote", "--cloudsync-session", "local=9"),
                 ("--mode", "assume", "--cloudsync-session", "local=9"))
        for options in cases:
            with self.subTest(options=options):
                self.cli("adopt", *options, code=2)
                self.assertEqual(sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*")), before)

    def test_cloud_sync_override_cannot_be_reused_across_destinations(self):
        self.config["destinations"].append({"name": "other", "remote": "test",
                                             "maps": [{"source": "local", "remote_base": "/other"}]})
        self.save()
        before = sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*"))
        result = self.cli("adopt", "--mode", "cloud-sync", "--cloudsync-session", "local=9", code=2)
        self.assertIn("--dest", result["error"])
        self.assertEqual(sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*")), before)

    def test_cloud_sync_override_source_must_be_mapped_to_selected_destination(self):
        extra_source = self.base / "extra-source"
        extra_source.mkdir()
        self.config["sources"].append({"name": "extra", "root": str(extra_source)})
        self.save()
        before = sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*"))
        self.cli("adopt", "--mode", "cloud-sync", "--cloudsync-session", "extra=9", code=2)
        self.assertEqual(sorted(path.relative_to(self.base).as_posix() for path in self.base.rglob("*")), before)

    def test_cloud_sync_valid_override_is_forwarded_to_one_destination(self):
        self.config["destinations"].append({"name": "other", "remote": "test",
                                             "maps": [{"source": "local", "remote_base": "/other"}]})
        self.save()
        self.cli("init")
        for value in ("9", "0009", "9223372036854775807"):
            args = parser().parse_args(["-c", str(self.config_path), "adopt", "--mode", "cloud-sync",
                                        "--dest", "test", "--cloudsync-dir", str(self.base / "index"),
                                        "--cloudsync-session", "local=" + value])
            with self.subTest(value=value), mock.patch("sync_scanner.cli.Rclone.validate"), \
                    mock.patch("sync_scanner.cli.Service.adopt", return_value={"exit_code": 0}) as adopt, \
                    mock.patch("sync_scanner.cli.Rclone.stat") as remote_stat, \
                    mock.patch("sync_scanner.cli.Rclone.list_files") as remote_list, \
                    mock.patch("sync_scanner.cli.Rclone.copy") as remote_copy:
                result = execute(args, time.monotonic())
            self.assertEqual(result["exit_code"], 0, result)
            selected, mode, sample, directory, overrides = adopt.call_args[0]
            self.assertEqual([destination["name"] for destination in selected], ["test"])
            self.assertEqual((mode, sample, directory, overrides),
                             ("cloud-sync", 200, str(self.base / "index"), {"local": int(value)}))
            remote_stat.assert_not_called()
            remote_list.assert_not_called()
            remote_copy.assert_not_called()

    def test_cloud_sync_automatic_session_selection_still_allows_all_destinations(self):
        self.config["destinations"].append({"name": "other", "remote": "test",
                                             "maps": [{"source": "local", "remote_base": "/other"}]})
        self.save()
        self.cli("init")
        args = parser().parse_args(["-c", str(self.config_path), "adopt", "--mode", "cloud-sync"])
        with mock.patch("sync_scanner.cli.Rclone.validate"), \
                mock.patch("sync_scanner.cli.Service.adopt", return_value={"exit_code": 0}) as adopt:
            result = execute(args, time.monotonic())
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual([destination["name"] for destination in adopt.call_args[0][0]], ["test", "other"])
        self.assertEqual(adopt.call_args[0][-1], {})

    def test_cloud_sync_override_scope_is_rechecked_after_lock_acquisition(self):
        owner = self

        class ChangedConfigLock(RunLock):
            def __enter__(self):
                acquired = super().__enter__()
                owner.config["destinations"].append({"name": "other", "remote": "test",
                                                       "maps": [{"source": "local", "remote_base": "/other"}]})
                owner.save()
                return acquired

        args = parser().parse_args(["-c", str(self.config_path), "adopt", "--mode", "cloud-sync",
                                    "--cloudsync-session", "local=9"])
        with mock.patch("sync_scanner.cli.RunLock", ChangedConfigLock), \
                mock.patch("sync_scanner.cli.Manifest") as manifest:
            with self.assertRaisesRegex(ConfigError, "--dest"):
                execute(args, time.monotonic())
        manifest.assert_not_called()
        self.assertFalse((self.base / "state.db").exists())
        self.assertFalse((self.base / "logs").exists())

    def test_doctor_reports_missing_binary_and_source_without_creating_state(self):
        self.config["general"]["rclone"] = str(self.base / "missing-rclone")
        self.source.rename(self.base / "unmounted")
        self.save()
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        result = self.cli("doctor", code=4)
        failed = {c["name"] for c in result["checks"] if not c["ok"]}
        self.assertIn("rclone", failed)
        self.assertIn("source:local", failed)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_doctor_reports_unsupported_filesystem_interfaces_without_traceback(self):
        config = load_config(self.config_path)
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        with mock.patch.object(os, "supports_dir_fd", set()):
            result = doctor(config, config["destinations"])
        self.assertEqual(result["exit_code"], 4)
        check = next(c for c in result["checks"] if c["name"] == "safe_filesystem")
        self.assertFalse(check["ok"])
        self.assertIn("安全扫描接口", check["detail"])
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_guard_preview_pause_and_explicit_approval_are_exposed_by_cli(self):
        self.config["change_guard"] = {"enabled": True, "max_affected_files": 0}
        self.save()
        self.cli("init")
        baseline = self.cli("plan", code=5)
        self.assertEqual(baseline["status"], "paused")
        approved = self.cli("approve-changes", "--token", baseline["change_guard"]["approval_token"])
        self.assertTrue(approved["change_guard"]["approved"])
        self.cli("plan")
        (self.source / "file.txt").write_bytes(b"modified content")
        paused = self.cli("run", code=5)
        self.assertEqual(paused["destinations"]["test"]["uploaded"], 0)
        self.assertTrue(self.cli("status")["change_guard"]["latched"])

        def snapshot():
            return {str(path): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
                    for path in self.base.rglob("*") if path.is_file()}

        before = snapshot()
        plan = self.cli("plan", code=5)
        self.cli("run", "--dry-run", code=5)
        self.assertEqual(snapshot(), before)
        self.cli("approve-changes", "--token", "invalid", code=5)
        self.cli("approve-changes", "--token", plan["change_guard"]["approval_token"])
        self.assertFalse(self.cli("status")["change_guard"]["latched"])
        connection = sqlite3.connect(self.config["general"]["db"])
        try:
            self.assertEqual(connection.execute("SELECT count(*) FROM upload").fetchone()[0], 0)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
