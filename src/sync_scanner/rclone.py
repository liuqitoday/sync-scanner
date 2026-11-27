"""Small, read-only-by-default adapter around the rclone executable.

Only ``list_files`` enumerates a remote tree.  ``copy`` is deliberately given
an explicit files-from list and forces those files to be transferred: deciding
whether a local file changed is the manifest's job, not WebDAV's mtime.
"""

import configparser
import json
import math
import os
import re
import shutil
import signal
import stat as stat_module
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Dict, Iterator, Optional, Set, Tuple
from urllib.parse import urlsplit

from .errors import ConfigError, ScannerError
from .retry import classify_error


@dataclass
class TransferResult:
    returncode: int
    bytes_transferred: Optional[int]
    copied: Set[str]
    budget_exhausted: bool = False
    error: Optional[str] = None
    failures: Dict = field(default_factory=dict)
    failure: Optional[Dict] = None


def read_failures(path):
    failures = {}
    shared = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("level") not in ("error", "fatal"):
                    continue
                diagnostic = classify_error(record.get("msg", ""))
                path = record.get("object")
                if _valid_rel_path(path):
                    failures[path] = diagnostic
                if diagnostic["scope"] == "destination":
                    if shared is None or diagnostic["kind"] == "permanent":
                        shared = diagnostic
    except FileNotFoundError:
        pass
    return failures, shared


def _valid_rel_path(value):
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    if any(part in ("", ".", "..") for part in value.split("/")):
        return False
    if "\n" in value or "\r" in value or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def remote_path(destination, mapping, rel_path=None):
    """Join a validated mapping without URL-encoding the rclone object name."""
    remote = destination["remote"]
    base = mapping["remote_base"]
    if (not isinstance(remote, str) or not re.fullmatch(r"[\w][\w .-]*", remote)
            or remote.rstrip() != remote):
        raise ConfigError("Invalid rclone remote name")
    if not isinstance(base, str) or any(c in base for c in "\r\n\x00"):
        raise ConfigError("Invalid remote_base")
    if any(part in (".", "..") for part in base.split("/")):
        raise ConfigError("remote_base must not contain . or .. segments")
    if rel_path is not None:
        if not _valid_rel_path(rel_path):
            raise ScannerError("Unsafe or unsupported relative remote path")
        base = base.rstrip("/") + "/" + rel_path
    return remote + ":" + base


def read_log(path):
    # type: (str) -> Tuple[Set[str], Optional[int]]
    """Recover only explicit successful copy records, even after a crash.

    A truncated last line is expected after power loss and proves nothing.
    The byte counter is rclone's conservative cumulative accounting counter.
    It includes failed attempts and may include read-buffer bytes discarded by
    HARD cutoff before reaching the network. It must not be described as an
    exact network traffic measurement or inferred from successful file sizes.
    """
    copied = set()  # type: Set[str]
    transferred = None  # type: Optional[int]
    try:
        stream = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return copied, transferred
    with stream:
        for line in stream:
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            message = record.get("msg", "")
            obj = record.get("object")
            if (record.get("level") == "info" and isinstance(message, str)
                    and re.match(r"^(Copied|Moved)(?:\s|$)", message)
                    and _valid_rel_path(obj)):
                copied.add(obj)
            stats = record.get("stats")
            count = stats.get("bytes") if isinstance(stats, dict) else None
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                transferred = max(transferred or 0, count)
    return copied, transferred


def parse_log(path, returncode=0):
    """Convenience form used by recovery and tests."""
    copied, transferred = read_log(path)
    return TransferResult(returncode, transferred, copied,
                          returncode in (8, 10),
                          None if returncode == 0 else "rclone exited with code %d" % returncode)


def _iter_json_array(stream):
    # type: (object) -> Iterator[Dict]
    """Read lsjson's array with bounded memory (one item plus a 64 KiB block)."""
    decoder = json.JSONDecoder()
    buffer = ""
    eof = False

    def more():
        nonlocal buffer, eof
        chunk = stream.read(65536)
        if chunk:
            buffer += chunk
        else:
            eof = True

    def whitespace():
        nonlocal buffer
        while True:
            buffer = buffer.lstrip()
            if buffer or eof:
                return
            more()

    whitespace()
    if not buffer.startswith("["):
        raise ScannerError("rclone returned invalid file-list JSON")
    buffer = buffer[1:]
    expect_value = True
    first = True
    while True:
        whitespace()
        if not buffer:
            raise ScannerError("rclone returned a truncated file list")
        if buffer.startswith("]"):
            if expect_value and not first:
                raise ScannerError("rclone returned invalid file-list JSON")
            buffer = buffer[1:]
            whitespace()
            if buffer:
                raise ScannerError("rclone returned trailing file-list data")
            return
        if not expect_value:
            if not buffer.startswith(","):
                raise ScannerError("rclone returned invalid file-list JSON")
            buffer = buffer[1:]
            expect_value = True
            whitespace()
        while True:
            try:
                value, end = decoder.raw_decode(buffer)
                break
            except ValueError:
                if eof:
                    raise ScannerError("rclone returned invalid file-list JSON")
                if len(buffer) > 8 * 1024 * 1024:
                    raise ScannerError("rclone returned an oversized file-list entry")
                more()
        if not isinstance(value, dict):
            raise ScannerError("rclone file-list entry is not an object")
        buffer = buffer[end:]
        expect_value = False
        first = False
        yield value


class Rclone:
    def __init__(self, config, lock_fds=()):
        self.config = config
        self.general = config["general"]
        self.executable = self.general["rclone"]
        self.config_path = self.general["rclone_config"]
        # flock locks survive a killed parent until the actual uploader exits.
        self.lock_fds = tuple(lock_fds)
        # Environment-specific remote overrides would bypass mapping parity.
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.upper().startswith("RCLONE_")}

    def validate(self):
        executable = shutil.which(self.executable)
        if not executable or not os.path.isfile(executable):
            raise ScannerError("rclone executable was not found or is not executable")
        self.executable = executable
        try:
            metadata = os.lstat(self.config_path)
        except OSError:
            raise ScannerError("rclone configuration file is missing or inaccessible")
        if not stat_module.S_ISREG(metadata.st_mode):
            raise ConfigError("rclone configuration must be a regular file, not a symlink")
        if stat_module.S_IMODE(metadata.st_mode) != 0o600:
            raise ConfigError("rclone configuration permissions must be 600")
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with open(self.config_path, encoding="utf-8") as stream:
                parser.read_file(stream)
        except (OSError, UnicodeError, configparser.Error):
            raise ConfigError("Cannot read the rclone configuration")
        for destination in self.config["destinations"]:
            remote = destination["remote"]
            if not parser.has_section(remote):
                # A missing remote is a per-destination failure, so it must not
                # prevent a different destination from completing its work.
                continue
            url = parser.get(remote, "url", fallback="")
            try:
                parsed = urlsplit(url)
            except ValueError:
                raise ConfigError("Invalid URL in rclone configuration")
            if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
                raise ConfigError("Use rclone user/pass fields; URLs must not contain credentials, queries or fragments")
            if parsed.path.rstrip("/").lower().endswith("/dav"):
                for mapping in destination.get("maps", []):
                    base = mapping["remote_base"].lower()
                    if base == "/dav" or base.startswith("/dav/"):
                        raise ConfigError("remote_base repeats /dav already present in the rclone URL")

    def _common(self, destination=None):
        g = self.general
        timeout = destination.get("timeout", g.get("timeout", "5m")) if destination else g.get("timeout", "5m")
        contimeout = destination.get("contimeout", g.get("contimeout", "30s")) if destination else g.get("contimeout", "30s")
        return ["--config", self.config_path, "--ask-password=false",
                "--use-json-log", "--log-level", "ERROR",
                "--retries", str(g.get("retries", 1)),
                "--low-level-retries", str(g.get("low_level_retries", 5)),
                "--timeout", str(timeout),
                "--contimeout", str(contimeout),
                "--tpslimit", str(g.get("tpslimit", 0.5)),
                "--tpslimit-burst", "1"]

    def _execute(self, arguments, stdout=subprocess.PIPE, timeout=None):
        process = None
        try:
            process = subprocess.Popen(
                [self.executable] + arguments,
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
                shell=False, env=self.environment, pass_fds=self.lock_fds,
                start_new_session=True,
            )
            output, error = process.communicate(timeout=timeout)
            return process.returncode, output or b"", error or b""
        except subprocess.TimeoutExpired:
            self._stop(process)
            return 10, b"", b""
        except OSError:
            if process is not None:
                self._stop(process)
            raise ScannerError("Unable to start rclone")
        except BaseException:
            if process is not None:
                self._stop(process)
            raise

    @staticmethod
    def _stop(process):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()

    @staticmethod
    def _error(operation, destination, code):
        # Never return rclone stderr: it can contain HTTP URLs or server bodies.
        return "rclone %s failed for destination %s (exit %d)" % (
            operation, destination["name"], code)

    def list_files(self, destination, mapping):
        """The only recursive remote operation; caller uses it during adopt."""
        arguments = ["lsjson", "-R", "--files-only", remote_path(destination, mapping)]
        arguments += self._common(destination)
        with tempfile.TemporaryFile(mode="w+b") as output:
            code, _, _ = self._execute(arguments, stdout=output)
            if code != 0:
                raise ScannerError(self._error("list", destination, code))
            output.seek(0)
            import io
            # detach keeps ownership of the temporary descriptor in its context.
            text = io.TextIOWrapper(output, encoding="utf-8")
            try:
                for item in _iter_json_array(text):
                    path = item.get("Path")
                    size = item.get("Size")
                    if (not _valid_rel_path(path) or not isinstance(size, int)
                            or isinstance(size, bool) or size < 0):
                        raise ScannerError("rclone returned an invalid remote file entry")
                    if not item.get("IsDir", False):
                        yield item
            except UnicodeError:
                raise ScannerError("rclone returned invalid UTF-8 in its file list")
            finally:
                text.detach()

    def stat(self, destination, mapping, rel_path):
        arguments = ["lsjson", "--stat", remote_path(destination, mapping, rel_path)]
        code, output, error = self._execute(arguments + self._common(destination))
        if code in (3, 4):
            diagnostic = error.decode("utf-8", errors="replace").lower()
            if not any(word in diagnostic for word in ("unauthorized", "forbidden", "401", "403")):
                return None
        if code != 0:
            raise ScannerError(self._error("stat", destination, code))
        try:
            item = json.loads(output.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise ScannerError("rclone returned invalid stat JSON")
        if not isinstance(item, dict) or item.get("IsDir", False):
            return None
        size = item.get("Size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ScannerError("rclone returned an invalid remote file size")
        return item

    def download(self, destination, mapping, rel_path, target):
        arguments = ["copyto", remote_path(destination, mapping, rel_path), target,
                     "--ignore-times", "--transfers", "1"]
        code, _, _ = self._execute(arguments + self._common(destination), stdout=subprocess.DEVNULL)
        if code != 0:
            raise ScannerError(self._error("download", destination, code))

    def copy(self, source, destination, mapping, files_path, log_path,
             max_bytes, max_seconds):
        if max_bytes <= 0 or not math.isfinite(max_seconds) or max_seconds <= 0:
            return TransferResult(8, 0, set(), True, "Upload budget exhausted")
        # Never append to an old attempt's log: its successes would be stale.
        # Creation is exclusive because an attempt's journal points at this file.
        try:
            descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
        except OSError:
            raise ScannerError("Cannot create a fresh rclone attempt log")
        g = self.general
        arguments = [
            "copy", source["root"], remote_path(destination, mapping),
            "--files-from-raw", files_path, "--no-traverse", "--ignore-times",
            "--transfers", str(g.get("transfers", 1)),
            "--checkers", str(g.get("checkers", 2)),
            "--tpslimit", str(g.get("tpslimit", 0.5)), "--tpslimit-burst", "1",
            "--bwlimit", destination.get("bwlimit", g.get("bwlimit", "2M")),
            # High-level retries rerun the entire command and --ignore-times
            # would upload successful files again. Retry pending paths next run.
            "--retries", "1",
            "--low-level-retries", str(g.get("low_level_retries", 5)),
            "--timeout", str(destination.get("timeout", g.get("timeout", "5m"))),
            "--contimeout", str(destination.get("contimeout", g.get("contimeout", "30s"))),
            "--max-transfer", "%dB" % max_bytes,
            "--max-duration", "%.6fs" % max_seconds,
            # HARD also cuts the current stream, including a changing source.
            # Its accounting counter can include discarded read-ahead bytes;
            # the actual network reader is clipped to the remaining allowance.
            "--cutoff-mode", "HARD", "--use-json-log", "--log-level", "INFO",
            "--stats", "1s", "--stats-log-level", "INFO", "--log-file", log_path,
            "--config", self.config_path, "--ask-password=false",
        ]
        # rclone normally enforces the duration itself.  The outer deadline also
        # bounds startup/finalization bugs and terminates the whole process group.
        code, _, _ = self._execute(arguments, stdout=subprocess.DEVNULL,
                                   timeout=max_seconds + 2)
        copied, transferred = read_log(log_path)
        failures, shared = read_failures(log_path)
        return TransferResult(code, transferred, copied, code in (8, 10),
                              None if code == 0 else self._error("copy", destination, code), failures, shared)
