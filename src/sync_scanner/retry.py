"""Persistent upload retry policy; successful paths never enter a retry batch."""

import random
import time

from .config import DEFAULT_RETRY, parse_duration
from .identity import destination_identity_for_config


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
        return destination_identity_for_config(self.config, dest)

    def destination(self, dest, *, identity=None):
        if self.db.schema_version < 3:
            return None
        _, did = self.db.ids(dest["maps"][0]["source"], dest["name"])
        row = self.db.conn.execute("SELECT * FROM retry_destination WHERE dest_id=?", (did,)).fetchone()
        return dict(row) if row and row["fingerprint"] == (identity or self.destination_identity(dest)) else None

    def state(self, row, destination=None):
        stopped = bool(row["retry_stopped"] or (self.policy["enabled"] and row["retry_failures"] >= self.policy["max_attempts"]))
        if stopped or (destination and destination["state"] == "stopped"):
            return "stopped"
        # A waiting destination gate only delays files that already failed once.
        # Plain pending files are still "ready"; the gate itself is reported
        # separately in retry_destination, so a one-minute cooldown must not
        # relabel the whole backlog as retry_waiting.
        waiting = row["retry_at"] > self.clock.time()
        if row["retry_failures"] and destination and destination["state"] == "waiting":
            waiting = True
        return "waiting" if waiting else "ready"

    def destination_state(self, dest, *, identity=None):
        row = self.destination(dest, identity=identity)
        if not row:
            return {"state": "ready", "next_retry_at": None, "attempts": 0, "reason": None}
        stopped = bool(row["stopped"] or (self.policy["enabled"] and row["failures"] >= self.policy["max_attempts"]))
        return {"state": "stopped" if stopped else ("waiting" if row["next_retry_at"] > self.clock.time() else "ready"),
                "next_retry_at": row["next_retry_at"], "attempts": row["failures"], "reason": row["reason"]}

    def report(self, rows, gate=None, source_name=None, limit=20, excluded=()):
        """Classify rows once and build the shared plan/status retry summary."""
        gate = gate or {"state": "ready", "next_retry_at": None, "reason": None}
        excluded = set(excluded)
        summary = {"ready": 0, "retry_waiting": 0, "retry_stopped": 0,
                   "retry_files": [], "next_retry_at": None, "retry_destination": gate}
        for row in rows:
            state = self.state(row, gate)
            summary[{"ready": "ready", "waiting": "retry_waiting", "stopped": "retry_stopped"}[state]] += 1
            key = (source_name, row["rel_path"]) if source_name is not None else None
            due = max(row["retry_at"], gate["next_retry_at"] or 0)
            if state != "stopped" and key not in excluded and (row["retry_failures"] or gate["state"] == "waiting"):
                summary["next_retry_at"] = (due if summary["next_retry_at"] is None
                                            else min(summary["next_retry_at"], due))
            if (row["retry_failures"] or state != "ready") and len(summary["retry_files"]) < limit:
                item = {"path": row["rel_path"], "state": state, "attempts": row["retry_failures"],
                        "next_retry_at": due,
                        "reason": gate["reason"] if gate["state"] != "ready" else row["retry_reason"]}
                if source_name is not None:
                    item["source"] = source_name
                summary["retry_files"].append(item)
        return summary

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
