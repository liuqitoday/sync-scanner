"""Persistent upload retry policy; successful paths never enter a retry batch."""

import hashlib
import json
import random
import re
import time
from email.utils import parsedate_to_datetime

from .config import DEFAULT_RETRY, parse_duration
from .db import fingerprint


def classify_error(message, now=None):
    """Extract only allowlisted diagnostics, never store provider URLs/bodies."""
    text = str(message)
    codes = re.findall(r"(?i)(?:HTTP(?:/\d(?:\.\d)?)?\s+|status(?:\s+code)?[\s:=]+|:\s*)([45]\d\d)\b", text)
    # rclone's WebDAV errors include e.g. "429 Too Many Requests".
    known = re.findall(r"\b(401|403|408|413|423|429|500|502|503|504|507)\s+(?:Unauthorized|Forbidden|Request|Payload|Locked|Too|Internal|Bad|Service|Gateway|Insufficient)", text, re.I)
    code = int((codes + known)[-1]) if codes or known else None
    permanent = code in (401, 403, 413, 507)
    # HTTP 500 and a slow per-object response are often object-specific
    # (for example OpenList refusing or timing out one oversized PUT). Keep
    # them file-scoped; the service promotes a batch to destination failure
    # only when no file in that batch succeeded. Auth/rate/transport failures
    # remain destination-wide.
    shared = code in (401, 403, 408, 423, 429, 502, 503, 504, 507)
    if code is None and re.search(
            r"(?i)connection refused|connection reset|no such host|network is unreachable|dial tcp.*timeout|i/o timeout|connection timed out", text):
        shared = True
    result = {"kind": "permanent" if permanent else "transient", "scope": "destination" if shared else "file",
              "reason": "HTTP %s" % code if code else "传输失败（未获得可识别的 HTTP 状态）", "retry_after": 0.0}
    match = re.search(r"(?i)retry-after\s*[:=]\s*([^\r\n]+)", text)
    if match:
        value = match.group(1).strip()
        try:
            if re.fullmatch(r"\d+", value):
                result["retry_after"] = min(float(value), 31536000)
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None:
                    result["retry_after"] = max(0, min(date.timestamp() - (time.time() if now is None else now), 31536000))
        except (ValueError, TypeError, OverflowError):
            pass
    return result


class RetryState:
    def __init__(self, config, db, clock=None):
        self.config, self.db = config, db
        self.clock = clock or time
        self.policy = dict(DEFAULT_RETRY)
        self.policy.update(config.get("retry", {}))

    def delay(self, attempt, retry_after=0):
        delay = parse_duration(self.policy["initial_delay"])
        maximum = parse_duration(self.policy["max_delay"])
        for _ in range(min(max(0, attempt - 1), 100)):
            delay = min(maximum, delay * self.policy["multiplier"])
        delay = min(maximum, delay * random.uniform(1, 1 + self.policy["jitter"]))
        return max(delay, retry_after)

    def destination_identity(self, dest):
        sources = {s["name"]: s for s in self.config["sources"]}
        values = sorted(fingerprint(self.config, sources[m["source"]], dest, m) for m in dest["maps"])
        return hashlib.sha256(json.dumps(values).encode("utf-8")).hexdigest()

    def destination(self, dest):
        if self.db.schema_version < 3:
            return None
        _, did = self.db.ids(dest["maps"][0]["source"], dest["name"])
        row = self.db.conn.execute("SELECT * FROM retry_destination WHERE dest_id=?", (did,)).fetchone()
        return dict(row) if row and row["fingerprint"] == self.destination_identity(dest) else None

    def state(self, row, destination=None):
        stopped = bool(row["retry_stopped"] or (self.policy["enabled"] and row["retry_failures"] >= self.policy["max_attempts"]))
        if stopped or (destination and destination["state"] == "stopped"):
            return "stopped"
        return "waiting" if row["retry_at"] > self.clock.time() or (destination and destination["state"] == "waiting") else "ready"

    def destination_state(self, dest):
        row = self.destination(dest)
        if not row:
            return {"state": "ready", "next_retry_at": None, "attempts": 0, "reason": None}
        stopped = bool(row["stopped"] or (self.policy["enabled"] and row["failures"] >= self.policy["max_attempts"]))
        return {"state": "stopped" if stopped else ("waiting" if row["next_retry_at"] > self.clock.time() else "ready"),
                "next_retry_at": row["next_retry_at"], "attempts": row["failures"], "reason": row["reason"]}

    def begin(self, row, did, sig):
        if not self.policy["enabled"]:
            return
        attempts = row["retry_failures"] + 1
        # Reserve the attempt before invoking the child, so crashes cannot grant
        # infinite attempts. A replayed Copied success removes this reservation.
        self.db.conn.execute("INSERT OR REPLACE INTO retry_file VALUES(?,?,?,?,?,?,?,?,?)",
                             (row["file_id"], did, sig, row["size"], row["mtime_ns"], attempts,
                              self.clock.time() + self.delay(attempts), int(attempts >= self.policy["max_attempts"]), "上传已开始，结果尚未确认"))

    def failed(self, row, did, sig, diagnostic):
        if not self.policy["enabled"]:
            return
        attempts = row["retry_failures"] + 1
        stopped = diagnostic["kind"] == "permanent" or attempts >= self.policy["max_attempts"]
        self.db.conn.execute("INSERT OR REPLACE INTO retry_file VALUES(?,?,?,?,?,?,?,?,?)",
                             (row["file_id"], did, sig, row["size"], row["mtime_ns"], attempts,
                              self.clock.time() + self.delay(attempts, diagnostic.get("retry_after", 0)), int(stopped), diagnostic["reason"]))

    def release_attempt(self, row, did):
        """A budget cutoff/local mutation is not a provider failure."""
        if not self.policy["enabled"]:
            return
        if row["retry_failures"]:
            self.db.conn.execute("UPDATE retry_file SET failures=?,next_retry_at=?,stopped=?,reason=? WHERE file_id=? AND dest_id=?",
                                 (row["retry_failures"], row["retry_at"], row["retry_stopped"], row["retry_reason"] or "运行预算中止", row["file_id"], did))
        else:
            self.db.conn.execute("DELETE FROM retry_file WHERE file_id=? AND dest_id=?", (row["file_id"], did))

    def destination_failed(self, dest, diagnostic):
        if not self.policy["enabled"]:
            return
        previous = self.destination(dest)
        attempts = (previous["failures"] if previous else 0) + 1
        _, did = self.db.ids(dest["maps"][0]["source"], dest["name"])
        stopped = diagnostic["kind"] == "permanent" or attempts >= self.policy["max_attempts"]
        self.db.conn.execute("INSERT OR REPLACE INTO retry_destination VALUES(?,?,?,?,?,?)",
                             (did, self.destination_identity(dest), attempts,
                              self.clock.time() + self.delay(attempts, diagnostic.get("retry_after", 0)), int(stopped), diagnostic["reason"]))

    def destination_succeeded(self, dest):
        if self.db.schema_version >= 3:
            _, did = self.db.ids(dest["maps"][0]["source"], dest["name"])
            self.db.conn.execute("DELETE FROM retry_destination WHERE dest_id=?", (did,))

    def reset(self, destinations):
        count = 0
        with self.db.conn:
            for dest in destinations:
                _, did = self.db.ids(dest["maps"][0]["source"], dest["name"])
                count += self.db.conn.execute("DELETE FROM retry_file WHERE dest_id=?", (did,)).rowcount
                self.db.conn.execute("DELETE FROM retry_destination WHERE dest_id=?", (did,))
        return {"exit_code": 0, "reset_files": count,
                "note": "已重置所选目的地的重试计数和等待时间；没有上传，也未解除异常变更暂停"}
