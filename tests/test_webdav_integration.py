"""End-to-end CLI checks using a real, isolated rclone WebDAV server.

Set RCLONE_TEST_BINARY to an installed/pinned rclone executable. These tests use
only temporary local files and a loopback server; no configured cloud is used.
"""

import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import URLError
from urllib.request import urlopen
from urllib.parse import urlsplit


REQUESTED_BINARY = os.environ.get("RCLONE_TEST_BINARY")
RCLONE_BINARY = shutil.which(REQUESTED_BINARY or "rclone")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(RCLONE_BINARY, "Set RCLONE_TEST_BINARY to run real CLI/WebDAV integration tests")
class WebDAVCLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-scanner-webdav-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.remote_root = self.root / "remote"
        self.remote_root.mkdir()
        self.local_sources = {
            "homes": self.root / "source homes",
            "sharephoto": self.root / "source photos",
        }
        self.same_size_name = 'nested/同尺寸 "quote".txt'
        self.initial = {
            "homes": {
                self.same_size_name: b"before",
                "deleted.txt": b"keep-on-remote",
                "empty.bin": b"",
            },
            "sharephoto": {
                "photo.jpg": b"photo-one",
                "subfolder/existing.txt": b"notes",
            },
        }
        for source_name, entries in self.initial.items():
            for relative, content in entries.items():
                self.write(self.local_sources[source_name] / relative, content)
                for destination in ("first", "second"):
                    self.write(self.remote_path(destination, source_name, relative), content)
        self.write(self.local_sources["homes"] / "@eaDir" / "thumb", b"excluded")
        for destination in ("first", "second"):
            self.write(self.remote_path(destination, "homes", "remote-only.txt"), b"retain")

        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        self.endpoint = "http://127.0.0.1:%d" % port
        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith("RCLONE_")
        }
        self.environment["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        self.environment["PYTHONDONTWRITEBYTECODE"] = "1"
        self.server = subprocess.Popen(
            [RCLONE_BINARY, "serve", "webdav", str(self.remote_root),
             "--addr", "127.0.0.1:%d" % port, "--log-level", "ERROR",
             "--dir-cache-time", "0s", "--config", os.devnull],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=self.environment,
        )
        self.addCleanup(self.stop_server)
        deadline = time.monotonic() + 10
        while True:
            try:
                with urlopen(self.endpoint, timeout=0.2):
                    break
            except (URLError, TimeoutError):
                if self.server.poll() is not None or time.monotonic() >= deadline:
                    self.fail("Local rclone WebDAV server failed to start")
                time.sleep(0.05)

        # Record argv and exec the real binary. This makes absence of remote
        # work observable without replacing rclone's transfer behavior.
        self.invocation_file = self.root / "rclone-invocations.jsonl"
        self.failure_flag = self.root / "fail-first-copy"
        self.wrapper = self.root / "rclone recorder"
        self.wrapper.write_text(
            "#!%s\n" % sys.executable
            + "import json, os, sys\n"
            + "with open(%r, 'a', encoding='utf-8') as stream:\n" % str(self.invocation_file)
            + "    stream.write(json.dumps({'pid': os.getpid(), 'argv': sys.argv[1:]}, ensure_ascii=False) + '\\n')\n"
            + "if (os.path.exists(%r) and len(sys.argv) > 3\n" % str(self.failure_flag)
            + "        and sys.argv[1] == 'copy' and sys.argv[3].startswith('first:')):\n"
            + "    raise SystemExit(5)\n"
            + "os.execv(%r, [%r] + sys.argv[1:])\n" % (RCLONE_BINARY, RCLONE_BINARY),
            encoding="utf-8",
        )
        self.wrapper.chmod(0o700)
        self.rclone_config = self.root / "rclone.conf"
        self.rclone_config.write_text(
            "[first]\ntype = webdav\nvendor = other\nurl = %s\n"
            "[second]\ntype = webdav\nvendor = other\nurl = %s\n"
            % (self.endpoint, self.endpoint), encoding="utf-8",
        )
        self.rclone_config.chmod(0o600)
        self.config = {
            "general": {
                "db": str(self.root / "state.db"),
                "log_dir": str(self.root / "logs"),
                "lock": str(self.root / "state.lock"),
                "rclone": str(self.wrapper),
                "rclone_config": str(self.rclone_config),
                "bwlimit": "100M",
                "transfers": 1,
                "checkers": 2,
                "tpslimit": 1000,
                "retries": 1,
                "low_level_retries": 1,
                "timeout": "3s",
                "contimeout": "1s",
                "max_transfer": "64M",
                "max_duration": "2m",
                "batch_size": 100,
            },
            "sources": [
                {"name": name, "root": str(path)}
                for name, path in self.local_sources.items()
            ],
            "destinations": [
                {"name": destination, "remote": destination,
                 "maps": [
                     {"source": name, "remote_base": "/%s/%s" % (destination, name)}
                     for name in self.local_sources
                 ]}
                for destination in ("first", "second")
            ],
        }
        self.config_file = self.root / "config with spaces.json"
        self.save_config()

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    @staticmethod
    def snapshot(root):
        """Ignore access times; compare file set, data, metadata and directories."""
        result = {}
        for path in sorted(root.rglob("*")):
            metadata = path.lstat()
            digest = None
            if stat.S_ISREG(metadata.st_mode):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[str(path.relative_to(root))] = (
                metadata.st_mode, metadata.st_size, metadata.st_mtime_ns, digest,
            )
        return result

    def save_config(self):
        self.config_file.write_text(json.dumps(self.config), encoding="utf-8")

    def remote_path(self, destination, source, relative):
        return self.remote_root / destination / source / relative

    def stop_server(self):
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=3)

    def cli(self, command, *arguments, expected=0):
        result = subprocess.run(
            [sys.executable, "-m", "sync_scanner", "-c", str(self.config_file),
             command] + list(arguments) + ["--json"],
            cwd=str(PROJECT_ROOT), env=self.environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=40,
        )
        self.assertEqual(
            result.returncode, expected,
            "%s returned %s\nstdout: %s\nstderr: %s"
            % (command, result.returncode, result.stdout, result.stderr),
        )
        try:
            output = json.loads(result.stdout)
        except ValueError:
            self.fail("CLI did not return valid JSON: %s\n%s" % (result.stdout, result.stderr))
        self.assertEqual(output["exit_code"], expected)
        return output

    def invocations(self):
        return [record["argv"] for record in self.invocation_records()]

    def invocation_records(self):
        if not self.invocation_file.exists():
            return []
        return [json.loads(line) for line in self.invocation_file.read_text(encoding="utf-8").splitlines()]

    def lock_is_busy(self):
        with open(self.config["general"]["lock"], "rb") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return False

    def initialize(self):
        before = self.snapshot(self.remote_root)
        self.cli("init")
        parity = self.cli("parity", "--sample", "100")
        for report in parity["destinations"].values():
            self.assertEqual(report["checked"], 5)
            self.assertEqual(report["passed"], 5)
            self.assertEqual(report["failed"], 0)
        adopted = self.cli("adopt", "--sample", "100")
        for report in adopted["destinations"].values():
            self.assertEqual(report["sources"]["homes"]["matched"], 3)
            self.assertEqual(report["sources"]["homes"]["remote_only"], 1)
            self.assertEqual(report["sources"]["sharephoto"]["matched"], 2)
        self.assertEqual(self.snapshot(self.remote_root), before)
        self.assertTrue(any(call[0] == "lsjson" and "-R" in call for call in self.invocations()))
        self.assertFalse(any(call[0] in ("copy", "copyto", "move", "sync") for call in self.invocations()))

    def test_delete_policy_mirrors_one_destination_and_keeps_the_other(self):
        self.config["change_guard"] = {"enabled": True, "max_affected_files": 1000,
                                       "max_affected_ratio": 0.10, "min_affected_files": 20}
        self.config["destinations"][1].update(missing_policy="delete", confirm_delete=True)
        self.save_config()
        self.initialize()
        self.cli("run")
        (self.local_sources["homes"] / "deleted.txt").unlink()

        plan = self.cli("plan", "--limit", "20")
        self.assertEqual(plan["destinations"]["first"]["deletable"], 0)
        self.assertEqual(plan["destinations"]["second"]["deletable"], 1)
        self.assertEqual([item["path"] for item in plan["destinations"]["second"]["delete_files"]],
                         ["deleted.txt"])

        result = self.cli("run")
        self.assertEqual(result["destinations"]["first"]["deleted"], 0)
        self.assertEqual(result["destinations"]["second"]["deleted"], 1)
        self.assertEqual(self.remote_path("first", "homes", "deleted.txt").read_bytes(), b"keep-on-remote")
        self.assertFalse(self.remote_path("second", "homes", "deleted.txt").exists())
        self.assertEqual(self.remote_path("second", "homes", "remote-only.txt").read_bytes(), b"retain")

        status = self.cli("status")
        self.assertEqual((status["destinations"]["first"]["missing"], status["destinations"]["first"]["deleted"]), (1, 0))
        self.assertEqual((status["destinations"]["second"]["missing"], status["destinations"]["second"]["deleted"]), (0, 1))

        deletes = [call for call in self.invocations() if call[0] == "delete"]
        self.assertEqual(len(deletes), 1)
        self.assertIn("--files-from-raw", deletes[0])
        self.assertIn("--no-traverse", deletes[0])
        self.assertNotIn("-R", deletes[0])

        calls_before = len(self.invocations())
        self.cli("run")
        self.assertEqual(len(self.invocations()), calls_before, "repeated run deleted or transferred again")

    def test_rename_budget_cutoff_keeps_remote_copy_until_later_upload(self):
        self.config["change_guard"] = {"enabled": True}
        self.config["destinations"][1].update(missing_policy="delete", confirm_delete=True)
        self.save_config()
        self.initialize()
        (self.local_sources["homes"] / "deleted.txt").rename(self.local_sources["homes"] / "renamed.txt")
        calls_before = self.invocations()

        limited = self.cli("run", "--dest", "second", "--max-transfer", "1B", expected=8)
        mirror = limited["destinations"]["second"]
        self.assertEqual((mirror["uploaded"], mirror["deleted"], mirror["delete_deferred"]), (0, 0, 1))
        self.assertEqual(self.invocations(), calls_before, "budget-limited rename must not delete the old copy")
        self.assertEqual(self.remote_path("second", "homes", "deleted.txt").read_bytes(), b"keep-on-remote")
        self.assertFalse(self.remote_path("second", "homes", "renamed.txt").exists())

        completed = self.cli("run", "--dest", "second")
        self.assertEqual(completed["destinations"]["second"]["uploaded"], 1)
        self.assertEqual(completed["destinations"]["second"]["deleted"], 1)
        self.assertEqual(self.remote_path("second", "homes", "renamed.txt").read_bytes(), b"keep-on-remote")
        self.assertFalse(self.remote_path("second", "homes", "deleted.txt").exists())
        calls = self.invocations()[len(calls_before):]
        self.assertLess(next(i for i, call in enumerate(calls) if call[0] == "copy"),
                        next(i for i, call in enumerate(calls) if call[0] == "delete"))

    def test_complete_incremental_workflow_and_offline_noop(self):
        self.initialize()
        before = self.snapshot(self.root)
        plan = self.cli("plan", "--limit", "20")
        preview = self.cli("run", "--dry-run")
        for output in (plan, preview):
            self.assertTrue(all(report["planned"] == 0 for report in output["destinations"].values()))
        self.assertEqual(self.snapshot(self.root), before, "plan/dry-run changed files or metadata")

        calls_before = self.invocations()
        first_run = self.cli("run")
        self.assertTrue(all(report["uploaded"] == 0 and report["bytes"] == 0
                            for report in first_run["destinations"].values()))
        self.assertEqual(self.invocations(), calls_before, "unchanged run invoked rclone")

        changed = self.local_sources["homes"] / self.same_size_name
        original_mtime = changed.stat().st_mtime_ns
        changed.write_bytes(b"after!")
        os.utime(str(changed), ns=(original_mtime + 2000000000, original_mtime + 2000000000))
        new_file = self.local_sources["sharephoto"] / "old mtime 新照片.jpg"
        new_file.write_bytes(b"new-file")
        os.utime(str(new_file), (946684800, 946684800))
        (self.local_sources["homes"] / "deleted.txt").unlink()

        before_plan = self.snapshot(self.root)
        plan = self.cli("plan", "--limit", "20")
        self.assertEqual(self.snapshot(self.root), before_plan)
        for report in plan["destinations"].values():
            self.assertEqual(report["planned"], 2)
            self.assertEqual(report["bytes"], 14)
            self.assertEqual(report["missing"], 1)
            self.assertEqual({entry["reason"] for entry in report["files"]}, {"new", "changed"})

        local_before = {name: self.snapshot(path) for name, path in self.local_sources.items()}
        invocation_offset = len(self.invocations())
        uploaded = self.cli("run")
        for destination, report in uploaded["destinations"].items():
            self.assertEqual(report["uploaded"], 2)
            self.assertEqual(report["bytes"], 14)
            self.assertEqual(report["failed"], 0)
            self.assertEqual(self.remote_path(destination, "homes", self.same_size_name).read_bytes(), b"after!")
            self.assertEqual(self.remote_path(destination, "sharephoto", new_file.name).read_bytes(), b"new-file")
            self.assertEqual(self.remote_path(destination, "homes", "deleted.txt").read_bytes(), b"keep-on-remote")
            self.assertEqual(self.remote_path(destination, "homes", "remote-only.txt").read_bytes(), b"retain")
            self.assertFalse(self.remote_path(destination, "homes", "@eaDir").exists())
        self.assertEqual({name: self.snapshot(path) for name, path in self.local_sources.items()}, local_before)
        for call in self.invocations()[invocation_offset:]:
            self.assertNotIn("-R", call, "daily upload performed recursive listing")
            if call[0] == "copy":
                for option in ("--files-from-raw", "--no-traverse", "--ignore-times"):
                    self.assertIn(option, call)
                self.assertEqual(call[call.index("--cutoff-mode") + 1], "HARD")

        verified = self.cli("verify", "--sample", "100", "--download", "2")
        for report in verified["destinations"].values():
            self.assertEqual(report["failed"], 0)
            self.assertEqual(report["downloaded"], 2)
            self.assertEqual(report["checked"], report["passed"])
        status = self.cli("status")
        for report in status["destinations"].values():
            self.assertEqual(report["missing"], 1)
            self.assertEqual(report["pending"], 0)

        calls_before = self.invocations()
        self.stop_server()
        repeated = self.cli("run")
        for report in repeated["destinations"].values():
            self.assertEqual(report["uploaded"], 0)
            self.assertEqual(report["bytes"], 0)
        self.assertEqual(self.invocations(), calls_before, "offline unchanged run attempted remote work")

    def test_global_budget_is_shared_between_sources_and_destinations(self):
        self.initialize()
        for path in self.local_sources.values():
            self.write(path / "budget-new.txt", b"1234")
        # Two complete 4-byte files fit, leaving insufficient space for a third.
        # The second destination cannot acquire a fresh per-process allowance.
        limited = self.cli("run", "--max-transfer", "10B", expected=8)
        self.assertEqual(limited["destinations"]["first"]["uploaded"], 2)
        self.assertEqual(limited["destinations"]["second"]["uploaded"], 0)
        self.assertEqual(sum(report["bytes"] for report in limited["destinations"].values()), 8)
        for source in self.local_sources:
            self.assertEqual(self.remote_path("first", source, "budget-new.txt").read_bytes(), b"1234")
            self.assertFalse(self.remote_path("second", source, "budget-new.txt").exists())
        pending = self.cli("plan")
        self.assertEqual(pending["destinations"]["first"]["planned"], 0)
        self.assertEqual(pending["destinations"]["second"]["planned"], 2)
        completed = self.cli("run", "--max-transfer", "64B")
        self.assertEqual(completed["destinations"]["first"]["uploaded"], 0)
        self.assertEqual(completed["destinations"]["second"]["uploaded"], 2)
        self.assertTrue(all(report["planned"] == 0 for report in self.cli("plan")["destinations"].values()))

    def test_destination_budget_does_not_block_the_other_destination(self):
        self.initialize()
        self.config["destinations"][0]["max_transfer"] = "5B"
        self.save_config()
        for path in self.local_sources.values():
            self.write(path / "budget-new.txt", b"1234")
        limited = self.cli("run", "--max-transfer", "64B", expected=8)
        self.assertEqual(limited["destinations"]["first"]["uploaded"], 1)
        self.assertEqual(limited["destinations"]["first"]["bytes"], 4)
        self.assertEqual(limited["destinations"]["second"]["uploaded"], 2)
        self.assertEqual(limited["destinations"]["second"]["bytes"], 8)
        self.assertEqual(self.cli("plan")["destinations"]["first"]["planned"], 1)

    def test_file_equal_to_budget_completes_and_other_destination_waits(self):
        self.initialize()
        self.write(self.local_sources["homes"] / "exact-budget.txt", b"1234")
        limited = self.cli("run", "--max-transfer", "4B", expected=8)
        report = limited["destinations"]["first"]
        self.assertEqual(report["uploaded"], 1)
        self.assertEqual(report["bytes"], 4)
        self.assertEqual(self.remote_path("first", "homes", "exact-budget.txt").read_bytes(), b"1234")
        self.assertEqual(limited["destinations"]["second"]["uploaded"], 0)
        self.assertFalse(self.remote_path("second", "homes", "exact-budget.txt").exists())
        completed = self.cli("run", "--dest", "second", "--max-transfer", "4B")
        self.assertEqual(completed["destinations"]["second"]["uploaded"], 1)
        self.assertEqual(completed["destinations"]["second"]["bytes"], 4)
        self.assertEqual(self.remote_path("second", "homes", "exact-budget.txt").read_bytes(), b"1234")

    def test_failed_destination_does_not_block_real_upload_to_other_destination(self):
        self.initialize()
        for path in self.local_sources.values():
            self.write(path / "failure-new.txt", b"1234")
        # Fault only the first destination's copy process. The endpoint and its
        # parity fingerprint remain unchanged; the other uses real WebDAV.
        self.failure_flag.write_text("return rclone retry-error code 5", encoding="utf-8")
        partial = self.cli("run", expected=1)
        self.assertEqual(partial["destinations"]["first"]["uploaded"], 0)
        self.assertEqual(partial["destinations"]["first"]["failed"], 2)
        self.assertEqual(partial["destinations"]["second"]["uploaded"], 2)
        for source in self.local_sources:
            self.assertFalse(self.remote_path("first", source, "failure-new.txt").exists())
            self.assertEqual(self.remote_path("second", source, "failure-new.txt").read_bytes(), b"1234")
        self.failure_flag.unlink()
        resumed = self.cli("run")
        self.assertEqual(resumed["destinations"]["first"]["uploaded"], 2)
        self.assertEqual(resumed["destinations"]["second"]["uploaded"], 0)

    def test_daily_rotation_and_sticky_guard_with_three_real_webdav_destinations(self):
        for source, entries in self.initial.items():
            for relative, content in entries.items():
                self.write(self.remote_path("third", source, relative), content)
        with self.rclone_config.open("a", encoding="utf-8") as stream:
            stream.write("[third]\ntype = webdav\nvendor = other\nurl = %s\n" % self.endpoint)
        self.config["destinations"].append({"name": "third", "remote": "third", "maps": [
            {"source": name, "remote_base": "/third/%s" % name} for name in self.local_sources]})
        today = datetime.now(timezone(timedelta(hours=8))).date()
        self.config["rotation"] = {"enabled": True, "start_date": today.isoformat(), "utc_offset": "+08:00"}
        self.config["change_guard"] = {"enabled": True, "max_affected_files": 1, "max_affected_ratio": 1}
        self.save_config()
        self.cli("init")
        self.cli("parity", "--sample", "100")
        self.cli("adopt")
        target = self.local_sources["homes"] / self.same_size_name
        metadata = target.stat()
        target.write_bytes(b"after!")
        os.utime(target, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 2000000000))

        # Changing the anchor simulates advancing the calendar; unit tests also
        # exercise an injected clock across midnight/month boundaries.
        for day, name in enumerate(("first", "second", "third")):
            self.config["rotation"]["start_date"] = (today - timedelta(days=day)).isoformat()
            self.save_config()
            before = self.snapshot(self.root)
            plan = self.cli("plan")
            dry = self.cli("run", "--dry-run")
            self.assertEqual(self.snapshot(self.root), before)
            self.assertEqual(list(plan["destinations"]), [name])
            self.assertEqual(plan["rotation"], dry["rotation"])
            copied = self.cli("run")
            self.assertEqual(copied["destinations"][name]["uploaded"], 1)
            self.assertEqual(self.remote_path(name, "homes", self.same_size_name).read_bytes(), b"after!")
            calls = self.invocations()
            self.assertEqual(self.cli("run")["destinations"][name]["uploaded"], 0)
            self.assertEqual(self.invocations(), calls)

        # Two changes in one source exceed the configured count threshold.
        for relative in (self.same_size_name, "deleted.txt"):
            path = self.local_sources["homes"] / relative
            path.write_bytes(b"suspicious overwrite")
        remote_before = self.snapshot(self.remote_root)
        calls = self.invocations()
        paused = self.cli("run", expected=5)
        self.assertTrue(paused["change_guard"]["latched"])
        self.config["rotation"]["start_date"] = (today - timedelta(days=3)).isoformat()
        self.save_config()
        self.assertEqual(self.cli("run", expected=5)["rotation"]["scheduled_destination"], "first")
        self.assertEqual(self.invocations(), calls)
        self.assertEqual(self.snapshot(self.remote_root), remote_before)
        self.assertTrue(self.cli("status")["change_guard"]["latched"])

        plan = self.cli("plan", expected=5)
        self.cli("approve-changes", "--token", plan["change_guard"]["approval_token"])
        self.assertEqual(self.invocations(), calls, "metadata approval contacted a remote")
        resumed = self.cli("run")
        self.assertEqual(resumed["destinations"]["first"]["uploaded"], 2)
        self.assertEqual(self.remote_path("second", "homes", self.same_size_name).read_bytes(), b"after!")
        self.assertEqual(self.remote_path("third", "homes", self.same_size_name).read_bytes(), b"after!")

    def start_failure_proxy(self, status, failure_count=None, path_prefix="/"):
        backend = urlsplit(self.endpoint)
        state = {"failures": 0, "put_times": [], "put_paths": [], "status": status, "limit": failure_count}

        class Proxy(BaseHTTPRequestHandler):
            def forward(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.command == "PUT":
                    state["put_times"].append(time.monotonic())
                    state["put_paths"].append(self.path)
                    if self.path.startswith(path_prefix) and state["status"] and (state["limit"] is None or state["failures"] < state["limit"]):
                        state["failures"] += 1
                        self.send_response(state["status"])
                        if state["status"] == 429:
                            self.send_header("Retry-After", "1")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                connection = http.client.HTTPConnection(backend.hostname, backend.port, timeout=5)
                try:
                    connection.request(self.command, self.path, body, dict(self.headers))
                    response = connection.getresponse()
                    data = response.read()
                    self.send_response(response.status)
                    for name, value in response.getheaders():
                        if name.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(name, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)
                finally:
                    connection.close()

            do_PUT = forward
            do_PROPFIND = forward
            do_MKCOL = forward
            do_HEAD = forward
            do_GET = forward
            do_DELETE = forward

            def log_message(self, *args):
                pass

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        self.rclone_config.write_text(self.rclone_config.read_text().replace(self.endpoint, "http://127.0.0.1:%d" % proxy.server_port))
        self.config["retry"] = {"enabled": True, "max_attempts": 3, "initial_delay": "1s", "max_delay": "4s", "jitter": 0}
        self.config["general"]["low_level_retries"] = 1
        self.save_config()
        return state

    def test_shared_openlist_remote_uses_paths_for_adoption_rotation_and_failure_isolation(self):
        for source, entries in self.initial.items():
            for relative, content in entries.items():
                self.write(self.remote_path("third", source, relative), content)
        self.config["destinations"].append({"name": "third", "remote": "first", "maps": [
            {"source": source, "remote_base": "/third/%s" % source} for source in self.local_sources]})
        for dest in self.config["destinations"]:
            dest["remote"] = "first"
        # One WebDAV configuration (URL and authentication) serves three roots.
        self.rclone_config.write_text("[first]\ntype = webdav\nvendor = other\nurl = %s\n" % self.endpoint)
        missing = {"first": "deleted.txt", "second": self.same_size_name, "third": "empty.bin"}
        for name, relative in missing.items():
            self.remote_path(name, "homes", relative).unlink()
        today = datetime.now(timezone(timedelta(hours=8))).date()
        self.config["rotation"] = {"enabled": True, "start_date": today.isoformat(), "utc_offset": "+08:00"}
        state = self.start_failure_proxy(403, path_prefix="/first/")
        self.cli("init")
        before = self.snapshot(self.remote_root)
        # No standalone parity: each destination has a different local-only set.
        adopted = self.cli("adopt", "--sample", "100")
        for name in missing:
            self.assertEqual(adopted["destinations"][name]["sources"]["homes"]["matched"], 2)
            self.assertEqual(adopted["destinations"][name]["sources"]["homes"]["local_only"], 1)
            plan = self.cli("plan", "--dest", name, "--limit", "20")
            self.assertEqual([f["path"] for f in plan["destinations"][name]["files"]], [missing[name]])
        self.assertEqual(self.snapshot(self.remote_root), before)

        for day, name in enumerate(missing):
            self.config["rotation"]["start_date"] = (today - timedelta(days=day)).isoformat()
            self.save_config()
            result = self.cli("run", expected=1 if name == "first" else 0)
            self.assertEqual(list(result["destinations"]), [name])
            self.assertEqual(result["destinations"][name]["uploaded"], 0 if name == "first" else 1)
            if name != "first":
                self.assertEqual(self.remote_path(name, "homes", missing[name]).read_bytes(), self.initial["homes"][missing[name]])
                calls = self.invocations()
                self.cli("run")
                self.assertEqual(calls, self.invocations(), "successful path should stay an offline noop")
        status = self.cli("status")["destinations"]
        self.assertEqual(status["first"]["retry_destination"]["state"], "stopped")
        self.assertEqual(status["first"]["retry_stopped"], 1)
        for name in ("second", "third"):
            self.assertEqual(status[name]["pending"], 0)
            self.assertEqual(status[name]["retry_destination"]["state"], "ready")
        self.assertEqual(state["failures"], 1)
        self.cli("retry-reset", "--dest", "second")
        calls = self.invocations()
        self.cli("run", "--dest", "first", expected=1)
        self.assertEqual(calls, self.invocations(), "resetting another root must not clear the stopped destination")

        state["status"] = None
        self.cli("retry-reset", "--dest", "first")
        result = self.cli("run", "--dest", "first")
        self.assertEqual(result["destinations"]["first"]["uploaded"], 1)
        for name, relative in missing.items():
            self.assertEqual(self.remote_path(name, "homes", relative).read_bytes(), self.initial["homes"][relative])
        copy_targets = {c[2] for c in self.invocations() if c[0] == "copy"}
        self.assertEqual(copy_targets, {"first:/%s/homes" % name for name in missing})
        # Repointing a destination cannot reuse the former root's approvals.
        self.config["destinations"][0]["maps"][0]["remote_base"] = "/replacement/homes"
        self.save_config()
        changed = self.cli("plan", "--dest", "first")
        self.assertTrue(changed["destinations"]["first"]["blocked"])
        self.assertEqual(changed["destinations"]["first"]["planned"], 3)
        self.assertEqual(self.cli("plan", "--dest", "second")["destinations"]["second"]["planned"], 0)

    def test_real_503_retries_and_recovers_with_observed_http_delays(self):
        state = self.start_failure_proxy(503, failure_count=2)
        self.initialize()
        self.write(self.local_sources["homes"] / "retry.txt", b"retry-content")
        result = self.cli("run", "--dest", "first")
        self.assertEqual(result["destinations"]["first"]["uploaded"], 1)
        self.assertEqual(result["destinations"]["first"]["retry_batches"], 2)
        self.assertEqual(len(state["put_times"]), 3)
        self.assertGreaterEqual(state["put_times"][1] - state["put_times"][0], 0.95)
        self.assertGreaterEqual(state["put_times"][2] - state["put_times"][1], 1.95)
        self.assertEqual(self.remote_path("first", "homes", "retry.txt").read_bytes(), b"retry-content")
        self.assertFalse(self.remote_path("second", "homes", "retry.txt").exists())

    def test_real_429_exhaustion_persists_and_explicit_reset_resumes(self):
        state = self.start_failure_proxy(429)
        self.initialize()
        self.write(self.local_sources["homes"] / "throttled.txt", b"pending")
        result = self.cli("run", "--dest", "first", expected=1)
        self.assertEqual(result["destinations"]["first"]["retry_stopped"], 1)
        self.assertEqual(result["destinations"]["first"]["retry_destination"]["state"], "stopped")
        calls = self.invocations()
        before = self.snapshot(self.root)
        self.cli("plan", "--dest", "first")
        self.cli("run", "--dest", "first", "--dry-run")
        self.assertEqual(self.snapshot(self.root), before)
        self.cli("run", "--dest", "first", expected=1)
        self.assertEqual(self.invocations(), calls)
        self.assertFalse(self.remote_path("first", "homes", "throttled.txt").exists())
        state["status"] = None
        self.cli("retry-reset", "--dest", "first")
        self.assertEqual(self.invocations(), calls)
        self.assertEqual(self.cli("run", "--dest", "first")["destinations"]["first"]["uploaded"], 1)

    def test_doctor_is_offline_readonly_and_detects_missing_remote(self):
        self.initialize()
        self.stop_server()
        before = self.snapshot(self.root)
        result = self.cli("doctor")
        self.assertTrue(all(c["ok"] for c in result["checks"]))
        # doctor invokes version directly through the recording wrapper, so
        # allow that audit record, while all manifest/source files stay intact.
        after = self.snapshot(self.root)
        before.pop(self.invocation_file.name, None)
        after.pop(self.invocation_file.name, None)
        self.assertEqual(before, after)
        self.config["destinations"][0]["remote"] = "undefined"
        self.save_config()
        broken = self.cli("doctor", expected=4)
        self.assertTrue(any(c["name"] == "remotes" and not c["ok"] for c in broken["checks"]))

    def test_sigkill_parent_replays_real_child_success_without_reupload(self):
        self.initialize()
        self.config["general"]["bwlimit"] = "128K"
        self.save_config()
        new_files = {"kill-small.bin": b"s" * 131072, "kill-large.bin": b"L" * 262144}
        for relative, content in new_files.items():
            self.write(self.local_sources["homes"] / relative, content)
        command = [sys.executable, "-m", "sync_scanner", "-c", str(self.config_file),
                   "run", "--dest", "first", "--json"]
        process = subprocess.Popen(
            command, cwd=str(PROJECT_ROOT), env=self.environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        copy_pid = None
        try:
            deadline = time.monotonic() + 15
            saw_success = False
            while time.monotonic() < deadline:
                for log_path in (self.root / "logs").glob("*/*.rclone.jsonl"):
                    for line in log_path.read_text(encoding="utf-8").splitlines():
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if (record.get("object") in new_files
                                and str(record.get("msg", "")).startswith("Copied")):
                            saw_success = True
                if saw_success:
                    break
                if process.poll() is not None:
                    output, errors = process.communicate(timeout=2)
                    self.fail("CLI finished before kill point: %r / %r" % (output, errors))
                time.sleep(0.02)
            self.assertTrue(saw_success, "No real Copied success record within 15 seconds")
            self.assertIsNone(process.poll(), "CLI completed before SIGKILL injection")
            copy_records = [record for record in self.invocation_records() if record["argv"][0] == "copy"]
            self.assertEqual(len(copy_records), 1)
            copy_pid = copy_records[0]["pid"]
            process.kill()
            process.communicate(timeout=3)
            self.assertEqual(process.returncode, -signal.SIGKILL)

            # The real child inherits the lock. Let it complete, then recover
            # the durable per-file log evidence from the interrupted batch.
            deadline = time.monotonic() + 20
            while self.lock_is_busy():
                if time.monotonic() >= deadline:
                    self.fail("Orphaned rclone did not release its inherited lock")
                time.sleep(0.05)
            for relative, content in new_files.items():
                self.assertEqual(self.remote_path("first", "homes", relative).read_bytes(), content)
            before_recovery = self.invocations()
            recovered = self.cli("run", "--dest", "first")
            self.assertEqual(recovered["recovered"], 2)
            self.assertEqual(recovered["destinations"]["first"]["uploaded"], 0)
            self.assertEqual(recovered["destinations"]["first"]["bytes"], 0)
            self.assertEqual(self.invocations(), before_recovery, "recovery reuploaded confirmed files")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=3)
            if copy_pid is None:
                copies = [record for record in self.invocation_records() if record["argv"][0] == "copy"]
                if copies:
                    copy_pid = copies[-1]["pid"]
            if copy_pid is not None and self.lock_is_busy():
                try:
                    os.killpg(copy_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
