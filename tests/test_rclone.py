import io
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import URLError
from urllib.request import urlopen
from urllib.parse import urlsplit

from sync_scanner.config import DEFAULT_GENERAL
from sync_scanner.errors import ConfigError, ScannerError
from sync_scanner.rclone import Rclone, _iter_json_array, read_deleted, read_failures, read_log, remote_path


class RcloneUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_file = self.root / "rclone.conf"
        self.config_file.write_text("[test]\ntype = webdav\nurl = http://localhost:8000/dav\n")
        self.config_file.chmod(0o600)
        self.config = {
            "general": dict(DEFAULT_GENERAL, rclone="/bin/echo", rclone_config=str(self.config_file)),
            "destinations": [{"name": "test", "remote": "test"}],
        }
        self.destination = self.config["destinations"][0]
        self.mapping = {"remote_base": "/backup"}
        self.rclone = Rclone(self.config)

    def test_validate_permissions_and_endpoint_credentials(self):
        self.rclone.validate()
        self.config_file.chmod(0o644)
        with self.assertRaises(ConfigError):
            self.rclone.validate()
        self.config_file.chmod(0o600)
        self.config_file.write_text("[test]\ntype = webdav\nurl = http://user:secret@localhost/dav\n")
        with self.assertRaises(ConfigError) as caught:
            self.rclone.validate()
        self.assertNotIn("secret", str(caught.exception))

    def test_missing_remote_does_not_block_other_destination(self):
        self.config["destinations"].append({"name": "other", "remote": "missing"})
        self.rclone.validate()

    def test_validate_rejects_duplicate_dav_prefix(self):
        self.destination["maps"] = [{"source": "homes", "remote_base": "/dav/backup"}]
        with self.assertRaises(ConfigError):
            self.rclone.validate()

    def test_environment_cannot_override_parity_endpoint(self):
        with mock.patch.dict(os.environ, {"RCLONE_CONFIG_TEST_URL": "http://other.invalid"}):
            adapter = Rclone(self.config)
        self.assertNotIn("RCLONE_CONFIG_TEST_URL", adapter.environment)

    def test_remote_path_preserves_unicode_spaces_and_quotes(self):
        value = remote_path(self.destination, self.mapping, '照片/a "b".jpg')
        self.assertEqual(value, 'test:/backup/照片/a "b".jpg')
        self.assertEqual(remote_path({"remote": "照片云"}, self.mapping), "照片云:/backup")
        for path in ("../a", "a/../b", "/a", "a\nb", "a\rb", "a//b"):
            with self.subTest(path=path), self.assertRaises(ScannerError):
                remote_path(self.destination, self.mapping, path)

    def test_read_failures_keeps_http_500_file_scoped(self):
        path = self.root / "failure.jsonl"
        path.write_text(json.dumps({
            "level": "error",
            "msg": "Failed to copy: unchunked simple update failed: Internal Server Error: 500 Internal Server Error",
            "object": "a",
        }) + "\n")
        failures, shared = read_failures(str(path))
        self.assertIsNone(shared)
        self.assertEqual(failures["a"]["scope"], "file")
        self.assertEqual(failures["a"]["reason"], "HTTP 500")

    def test_read_failures_keeps_response_header_timeout_file_scoped(self):
        path = self.root / "timeout.jsonl"
        path.write_text(json.dumps({
            "level": "error",
            "msg": "Failed to copy: unchunked simple update failed: net/http: timeout awaiting response headers",
            "object": "a",
        }) + "\n")
        failures, shared = read_failures(str(path))
        self.assertIsNone(shared)
        self.assertEqual(failures["a"]["scope"], "file")

    def test_read_log_uses_success_evidence_and_actual_transfer_counter(self):
        path = self.root / "attempt.jsonl"
        records = [
            {"level": "info", "msg": "Copied (new)", "object": "照片/x.jpg"},
            {"level": "error", "msg": "Copied failed", "object": "failed.jpg"},
            {"level": "info", "msg": "Unchanged skipping", "object": "old.jpg"},
            {"level": "info", "msg": "Copied (new)", "object": "../unsafe"},
            {"level": "info", "stats": {"bytes": 10}},
            {"level": "info", "stats": {"bytes": 30}},
            {"level": "info", "stats": {"bytes": 20}},
        ]
        path.write_text("\n".join(json.dumps(x) for x in records) + '\n{"level":"info",')
        self.assertEqual(read_log(str(path)), ({"照片/x.jpg"}, 30))
        self.assertEqual(read_log(str(self.root / "absent")), (set(), None))

    def test_read_deleted_only_accepts_explicit_safe_records(self):
        path = self.root / "delete.jsonl"
        records = [
            {"level": "info", "msg": "Deleted", "object": "照片/x.jpg"},
            {"level": "info", "msg": "Deleted", "object": "../unsafe"},
            {"level": "info", "msg": "Deleted file failed", "object": "not-a-delete.jpg"},
            {"level": "error", "msg": "Deleted", "object": "error-level.jpg"},
        ]
        path.write_text("\n".join(json.dumps(x) for x in records) + '\n{"level":"info","msg":"Deleted",')
        self.assertEqual(read_deleted(str(path)), {"照片/x.jpg"})
        self.assertEqual(read_deleted(str(self.root / "absent")), set())

    def test_delete_is_list_limited_and_never_recursively_lists(self):
        files = self.root / "delete.files"
        files.write_text("a\nb\n")
        log = self.root / "delete.jsonl"
        with mock.patch.object(self.rclone, "_execute", return_value=(0, b"", b"")) as run:
            result = self.rclone.delete(self.destination, self.mapping, str(files), str(log), 30)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ["delete", "test:/backup"])
        for flag in ("--files-from-raw", "--no-traverse"):
            self.assertIn(flag, argv)
        self.assertNotIn("-R", argv)
        self.assertNotIn("--rmdirs", argv)
        self.assertEqual(argv[argv.index("--files-from-raw") + 1], str(files))
        self.assertEqual(argv[argv.index("--checkers") + 1], "2")
        self.assertEqual(argv[argv.index("--max-duration") + 1], "30.000000s")
        self.assertEqual(argv[argv.index("--stats") + 1], "0")
        self.assertEqual(argv[argv.index("--retries") + 1], "1")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.budget_exhausted)
        self.assertIsNone(result.error)

    def test_delete_reports_partial_evidence_and_budget_exhaustion(self):
        files = self.root / "delete.files"
        files.write_text("a\nb\n")
        log = self.root / "partial.jsonl"

        def execute(arguments, stdout=None, timeout=None):
            Path(arguments[arguments.index("--log-file") + 1]).write_text(
                json.dumps({"level": "info", "msg": "Deleted", "object": "a"}) + "\n")
            return 1, b"", b""

        with mock.patch.object(self.rclone, "_execute", side_effect=execute):
            result = self.rclone.delete(self.destination, self.mapping, str(files), str(log), 30)
        self.assertEqual(result.deleted, {"a"})
        self.assertFalse(result.budget_exhausted)
        self.assertIn("delete", result.error)
        with mock.patch.object(self.rclone, "_execute", return_value=(10, b"", b"")):
            result = self.rclone.delete(self.destination, self.mapping, str(files), str(self.root / "timeout.jsonl"), 1)
        self.assertTrue(result.budget_exhausted)
        self.assertEqual(result.returncode, 10)

    def test_delete_requires_a_fresh_log(self):
        files = self.root / "delete.files"
        files.write_text("a\n")
        log = self.root / "existing.jsonl"
        log.write_text("old evidence\n")
        with self.assertRaises(ScannerError):
            self.rclone.delete(self.destination, self.mapping, str(files), str(log), 30)
        self.assertEqual(log.read_text(), "old evidence\n")

    def test_json_array_streams_large_entries_and_rejects_truncation(self):
        entries = [{"Path": "x" * 70000, "Size": 0}, {"Path": "a", "Size": 1}]
        self.assertEqual(list(_iter_json_array(io.StringIO(json.dumps(entries)))), entries)
        self.assertEqual(list(_iter_json_array(io.StringIO("[]  \n"))), [])
        for value in ("", "{}", "[{}", "[{},]", "[]oops", "[null]"):
            with self.subTest(value=value), self.assertRaises(ScannerError):
                list(_iter_json_array(io.StringIO(value)))

    def test_stat_distinguishes_missing_auth_failure_and_bad_response(self):
        with mock.patch.object(self.rclone, "_execute", return_value=(4, b"", b"object not found")):
            self.assertIsNone(self.rclone.stat(self.destination, self.mapping, "a"))
        for code, diagnostic in ((3, b"403 Forbidden"), (1, b"https://user:secret@host error")):
            with self.subTest(code=code), mock.patch.object(
                    self.rclone, "_execute", return_value=(code, b"", diagnostic)):
                with self.assertRaises(ScannerError) as caught:
                    self.rclone.stat(self.destination, self.mapping, "a")
                self.assertNotIn("secret", str(caught.exception))
        with mock.patch.object(self.rclone, "_execute", return_value=(0, b'{"Size": true}', b"")):
            with self.assertRaises(ScannerError):
                self.rclone.stat(self.destination, self.mapping, "a")

    def test_only_adopt_list_is_recursive(self):
        recorded = []

        def execute(arguments, stdout=None, timeout=None):
            recorded.append(arguments)
            if "-R" in arguments:
                stdout.write(b'[{"Path":"a", "Size":0, "IsDir":false}]')
                return 0, b"", b""
            return 0, b'{"Path":"a", "Size":0, "IsDir":false}', b""

        with mock.patch.object(self.rclone, "_execute", side_effect=execute):
            self.assertEqual(len(list(self.rclone.list_files(self.destination, self.mapping))), 1)
            self.rclone.stat(self.destination, self.mapping, "a")
        self.assertIn("-R", recorded[0])
        self.assertNotIn("-R", recorded[1])
        self.assertIn("--stat", recorded[1])

    def test_copy_is_forced_restricted_and_hard_budgeted(self):
        path = str(self.root / "new.jsonl")
        self.destination.update(timeout="9m", contimeout="45s")
        with mock.patch.object(self.rclone, "_execute", return_value=(10, b"", b"")) as run:
            result = self.rclone.copy({"root": str(self.root)}, self.destination, self.mapping,
                                      str(self.root / "files.txt"), path, 23, 1.25)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ["copy", str(self.root), "test:/backup"])
        for flag in ("--no-traverse", "--files-from-raw", "--ignore-times"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--max-transfer") + 1], "23B")
        self.assertEqual(argv[argv.index("--cutoff-mode") + 1], "HARD")
        self.assertEqual(argv[argv.index("--transfers") + 1], "1")
        self.assertEqual(argv[argv.index("--retries") + 1], "1")
        self.assertEqual(argv[argv.index("--timeout") + 1], "9m")
        self.assertEqual(argv[argv.index("--contimeout") + 1], "45s")
        self.assertTrue(result.budget_exhausted)
        self.assertIsNone(result.bytes_transferred)
        with self.assertRaises(ScannerError):
            self.rclone.copy({"root": str(self.root)}, self.destination, self.mapping,
                             "files", path, 23, 1.25)


RCLONE_BINARY = os.environ.get("RCLONE_TEST_BINARY") or shutil.which("rclone")


@unittest.skipUnless(RCLONE_BINARY, "Set RCLONE_TEST_BINARY to run real WebDAV integration tests")
class RcloneWebDAVTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.remote_root = self.root / "remote"
        self.source.mkdir()
        self.remote_root.mkdir()
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        self.server = subprocess.Popen(
            [RCLONE_BINARY, "serve", "webdav", str(self.remote_root),
             "--addr", "127.0.0.1:%d" % port, "--log-level", "ERROR",
             "--dir-cache-time", "0s"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop_server)
        endpoint = "http://127.0.0.1:%d" % port
        deadline = time.monotonic() + 10
        while True:
            try:
                with urlopen(endpoint, timeout=0.2):
                    break
            except (URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    self.fail("Local rclone WebDAV server failed to start")
                time.sleep(0.05)
        self.config_file = self.root / "rclone.conf"
        self.config_file.write_text("[test]\ntype = webdav\nvendor = other\nurl = %s\n" % endpoint)
        self.config_file.chmod(0o600)
        self.config = {
            "general": dict(DEFAULT_GENERAL, **{
                "rclone": RCLONE_BINARY, "rclone_config": str(self.config_file),
                "tpslimit": 0, "retries": 1, "low_level_retries": 1,
                "bwlimit": "100M", "timeout": "5s", "contimeout": "2s",
            }),
            "destinations": [{"name": "test", "remote": "test"}],
        }
        self.destination = self.config["destinations"][0]
        self.mapping = {"remote_base": "/backup"}
        (self.remote_root / "backup").mkdir()
        self.rclone = Rclone(self.config)
        self.rclone.validate()

    def stop_server(self):
        self.server.terminate()
        try:
            self.server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()

    def test_real_list_stat_copy_same_size_change_zero_bytes_and_download(self):
        relative = '照片/a "b".txt'
        local = self.source / relative
        remote = self.remote_root / "backup" / relative
        local.parent.mkdir()
        remote.parent.mkdir()
        local.write_bytes(b"BBBB")
        remote.write_bytes(b"AAAA")
        (self.source / "zero").write_bytes(b"")
        listing = list(self.rclone.list_files(self.destination, self.mapping))
        self.assertEqual([(x["Path"], x["Size"]) for x in listing], [(relative, 4)])
        self.assertEqual(self.rclone.stat(self.destination, self.mapping, relative)["Size"], 4)
        self.assertIsNone(self.rclone.stat(self.destination, self.mapping, "missing"))
        files = self.root / "files.txt"
        files.write_text(relative + "\nzero\n")
        result = self.rclone.copy({"root": str(self.source)}, self.destination, self.mapping,
                                  str(files), str(self.root / "copy.jsonl"), 100000, 30)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.copied, {relative, "zero"})
        self.assertEqual(result.bytes_transferred, 4)
        self.assertEqual(remote.read_bytes(), b"BBBB")
        self.assertEqual((self.remote_root / "backup/zero").read_bytes(), b"")
        recovered = self.root / "recovered"
        self.rclone.download(self.destination, self.mapping, relative, str(recovered))
        self.assertEqual(recovered.read_bytes(), local.read_bytes())

    def test_real_delete_uses_the_explicit_list_and_skips_absent_files(self):
        backup = self.remote_root / "backup"
        (backup / "nested").mkdir()
        quoted = '照片 "b".txt'
        for relative in ("a.txt", "nested/b.txt", quoted, "keep.txt"):
            (backup / relative).write_bytes(b"data")
        files = self.root / "delete.files"
        files.write_text("a.txt\nnested/b.txt\n" + quoted + "\nabsent.txt\n")
        result = self.rclone.delete(self.destination, self.mapping, str(files),
                                    str(self.root / "delete.jsonl"), 30)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.deleted, {"a.txt", "nested/b.txt", quoted})
        self.assertFalse((backup / "a.txt").exists())
        self.assertFalse((backup / "nested/b.txt").exists())
        self.assertFalse((backup / quoted).exists())
        self.assertTrue((backup / "keep.txt").exists())
        self.assertTrue((backup / "nested").is_dir())
        absent = self.root / "absent.files"
        absent.write_text("absent.txt\n")
        result = self.rclone.delete(self.destination, self.mapping, str(absent),
                                    str(self.root / "absent.jsonl"), 30)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.deleted, set())

    def test_real_byte_budget_and_duration_exit_codes(self):
        (self.source / "large").write_bytes(b"x" * 262144)
        files = self.root / "files.txt"
        files.write_text("large\n")
        result = self.rclone.copy({"root": str(self.source)}, self.destination, self.mapping,
                                  str(files), str(self.root / "budget.jsonl"), 1, 10)
        self.assertEqual(result.returncode, 8, result)
        self.assertTrue(result.budget_exhausted)
        self.assertNotIn("large", result.copied)
        # The counter conservatively includes the read buffer: it does not
        # measure exact wire bytes (verified separately through an HTTP proxy).
        self.assertGreaterEqual(result.bytes_transferred, 1)
        result = self.rclone.copy({"root": str(self.source)}, self.destination, self.mapping,
                                  str(files), str(self.root / "exact.jsonl"), 262144, 10)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.bytes_transferred, 262144)
        self.destination["bwlimit"] = "1K"
        result = self.rclone.copy({"root": str(self.source)}, self.destination, self.mapping,
                                  str(files), str(self.root / "duration.jsonl"), 524288, 0.1)
        self.assertEqual(result.returncode, 10, result)
        self.assertTrue(result.budget_exhausted)

    def test_hard_cutoff_clips_actual_put_body_despite_read_buffer_accounting(self):
        backend = urlsplit(self.config_file.read_text().split("url = ")[1].strip())
        received = []

        class CountingProxy(BaseHTTPRequestHandler):
            def do_PUT(self):
                self.connection.settimeout(3)
                advertised = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(advertised)
                received.append((advertised, len(body)))
                try:
                    self.send_response(500)
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def forward(self):
                connection = http.client.HTTPConnection(backend.hostname, backend.port, timeout=3)
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                connection.request(self.command, self.path, body=body, headers=dict(self.headers))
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
                connection.close()

            do_PROPFIND = forward
            do_MKCOL = forward
            do_HEAD = forward
            do_DELETE = forward

            def log_message(self, *args):
                pass

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), CountingProxy)
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        self.config_file.write_text(
            "[test]\ntype = webdav\nvendor = other\nurl = http://127.0.0.1:%d\n" % proxy.server_port)
        (self.source / "large").write_bytes(b"x" * 65536)
        files = self.root / "files.txt"
        files.write_text("large\n")
        result = self.rclone.copy({"root": str(self.source)}, self.destination, self.mapping,
                                  str(files), str(self.root / "wire.jsonl"), 1, 10)
        self.assertEqual(result.returncode, 8, result)
        self.assertEqual(received, [(65536, 1)])
        self.assertGreaterEqual(result.bytes_transferred, sum(size for _, size in received))


if __name__ == "__main__":
    unittest.main()
