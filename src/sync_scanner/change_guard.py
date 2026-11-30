"""A sticky upload pause based on a separately accepted metadata baseline.

This stores one metadata baseline, not file contents or historical versions.
Ordinary scans and failed uploads cannot acknowledge suspicious changes.
"""

import hashlib
import hmac
import json
import time

from .config import DEFAULT_CHANGE_GUARD
from .errors import ConfigError, ScannerError


class ChangeGuard:
    def __init__(self, config, manifest):
        self.config = config
        self.db = manifest
        self.policy = dict(DEFAULT_CHANGE_GUARD)
        self.policy.update(config.get("change_guard", {}))

    def hold(self):
        if self.db.schema_version < 2:
            return None
        row = self.db.conn.execute("SELECT paused_at,details FROM guard_hold WHERE id=1").fetchone()
        if not row:
            return None
        try:
            details = json.loads(row["details"])
            if not isinstance(details, dict):
                raise ValueError()
        except (ValueError, TypeError):
            raise ScannerError("异常保护的暂停记录损坏，拒绝自动解除；请检查 manifest", 4)
        return {"paused_at": row["paused_at"], "details": details}

    @property
    def active(self):
        # A latched pause survives disabling thresholds in the config.
        return self.policy["enabled"] or self.hold() is not None

    @staticmethod
    def identity(source):
        value = {key: source.get(key, []) for key in ("name", "root", "include", "exclude")}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()

    def _source_id(self, source):
        row = self.db.conn.execute("SELECT id FROM source WHERE name=?", (source["name"],)).fetchone()
        return row[0] if row else -1

    def _baseline(self, source_id):
        if self.db.schema_version < 2:
            return None
        return self.db.conn.execute("SELECT * FROM guard_baseline WHERE source_id=?", (source_id,)).fetchone()

    def evaluate(self, stats):
        hold = self.hold()
        report = {"enabled": self.policy["enabled"], "blocked": False, "latched": bool(hold),
                  "sources": {}, "reasons": [], "approval_token": None}
        if not self.policy["enabled"] and hold is None:
            return report
        complete = True
        if hold:
            report["reasons"].append("此前已因异常或缺少可信基准暂停；需核对后显式批准，重试或换日不会解除")
            report["hold"] = hold
        for source in self.config["sources"]:
            name = source["name"]
            sid = self._source_id(source)
            baseline = self._baseline(sid)
            current_count = self.db.conn.execute("SELECT count(*) FROM observed WHERE source=?", (name,)).fetchone()[0]
            info = {"baseline_files": 0, "current_files": current_count, "changed": 0,
                    "missing": 0, "new": current_count, "affected": 0, "ratio": 0.0,
                    "unreadable": 0, "reasons": [], "sample": []}
            source_stats = stats.get(name)
            if source_stats is None or source_stats.get("errors", 0):
                complete = False
                info["reasons"].append("扫描不完整，不能确认当前变更或批准新的基准")
            if baseline is None or baseline["fingerprint"] != self.identity(source):
                info["reasons"].append("缺少匹配当前源路径/筛选规则的可信基准；需要首次接管或核对后批准")
            else:
                rows = self.db.conn.execute("""SELECT count(*) AS baseline_files,
                  COALESCE(SUM(CASE WHEN o.rel_path IS NOT NULL AND (o.size!=b.size OR o.mtime_ns!=b.mtime_ns) THEN 1 ELSE 0 END),0) AS changed,
                  COALESCE(SUM(CASE WHEN o.rel_path IS NULL THEN 1 ELSE 0 END),0) AS missing
                  FROM guard_file b LEFT JOIN observed o ON o.source=? AND o.rel_path=b.rel_path WHERE b.source_id=?""", (name, sid)).fetchone()
                info.update(dict(rows))
                info["new"] = self.db.conn.execute("""SELECT count(*) FROM observed o WHERE o.source=? AND
                  NOT EXISTS(SELECT 1 FROM guard_file b WHERE b.source_id=? AND b.rel_path=o.rel_path)""", (name, sid)).fetchone()[0]
                info["unreadable"] = self.db.conn.execute("""SELECT count(*) FROM guard_file b WHERE b.source_id=? AND
                  EXISTS(SELECT 1 FROM scan_error e WHERE e.source=? AND (e.prefix='' OR b.rel_path=e.prefix
                    OR substr(b.rel_path,1,length(e.prefix)+1)=e.prefix||'/'))""", (sid, name)).fetchone()[0]
                if info["unreadable"]:
                    complete = False
                    info["reasons"].append("原有文件不可安全读取，可能发生权限、类型或符号链接变化")
                info["affected"] = info["changed"] + info["missing"]
                info["ratio"] = info["affected"] / info["baseline_files"] if info["baseline_files"] else 0.0
                if info["affected"] > self.policy["max_affected_files"]:
                    info["reasons"].append("修改/消失文件数 %d 超过上限 %d" % (info["affected"], self.policy["max_affected_files"]))
                if info["affected"] >= self.policy["min_affected_files"] and info["ratio"] > self.policy["max_affected_ratio"]:
                    info["reasons"].append("修改/消失比例 %.2f%% 超过上限 %.2f%%" % (info["ratio"] * 100, self.policy["max_affected_ratio"] * 100))
                info["sample"] = [dict(row) for row in self.db.conn.execute("""SELECT b.rel_path AS path,
                  CASE WHEN o.rel_path IS NULL THEN 'missing' ELSE 'changed' END AS reason,
                  b.size AS previous_size,o.size AS current_size FROM guard_file b
                  LEFT JOIN observed o ON o.source=? AND o.rel_path=b.rel_path WHERE b.source_id=? AND
                  (o.rel_path IS NULL OR o.size!=b.size OR o.mtime_ns!=b.mtime_ns) ORDER BY b.rel_path LIMIT 20""", (name, sid))]
            report["sources"][name] = info
            report["reasons"].extend("%s: %s" % (name, reason) for reason in info["reasons"])
        report["blocked"] = bool(report["reasons"])
        if complete:
            report["approval_token"] = self._token()
        return report

    def _token(self):
        digest = hashlib.sha256()
        baselines = [dict(row) for row in self.db.conn.execute("SELECT * FROM guard_baseline ORDER BY source_id")] if self.db.schema_version >= 2 else []
        context = {"sources": self.config["sources"], "policy": self.policy,
                   "baselines": baselines, "hold": self.hold()}
        digest.update(json.dumps(context, sort_keys=True).encode("utf-8"))
        for row in self.db.conn.execute("SELECT source,rel_path,size,mtime_ns,inode FROM observed ORDER BY source,rel_path"):
            digest.update(json.dumps(tuple(row), ensure_ascii=True).encode("ascii"))
            digest.update(b"\n")
        return digest.hexdigest()[:32]

    def latch(self, report):
        if not report["blocked"]:
            return
        if self.hold() is None:
            details = {"reasons": report["reasons"], "sources": report["sources"]}
            with self.db.conn:
                self.db.conn.execute("INSERT INTO guard_hold VALUES(1,?,?)", (time.time(), json.dumps(details, ensure_ascii=False)))
        report["latched"] = True
        report["hold"] = self.hold()
        if report["approval_token"]:
            report["approval_token"] = self._token()

    def _replace(self, source):
        sid = self._source_id(source)
        self.db.conn.execute("DELETE FROM guard_file WHERE source_id=?", (sid,))
        self.db.conn.execute("INSERT INTO guard_file SELECT ?,rel_path,size,mtime_ns FROM observed WHERE source=?", (sid, source["name"]))
        self.db.conn.execute("INSERT OR REPLACE INTO guard_baseline VALUES(?,?,?)", (sid, self.identity(source), time.time()))

    def initialize_from_adopt(self, source):
        if not self.policy["enabled"] or self.hold() is not None:
            return
        baseline = self._baseline(self._source_id(source))
        # An existing baseline is kept unless the source identity (path,
        # include or exclude rules) changed.  A changed identity can only be
        # accepted by an explicit adopt, which is what the caller is doing.
        if baseline is not None and baseline["fingerprint"] == self.identity(source):
            return
        with self.db.conn:
            self._replace(source)

    def accept_success(self, sources):
        if not self.policy["enabled"] or self.hold() is not None:
            return
        with self.db.conn:
            for source in sources:
                self._replace(source)

    def approve(self, stats, token):
        if not self.active:
            raise ConfigError("change_guard 未启用且没有暂停记录，无需批准变更")
        report = self.evaluate(stats)
        expected = report["approval_token"]
        if expected is None:
            raise ScannerError("当前扫描不完整，不能批准变更；请恢复源目录可读性", 5)
        if (not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token)
                or not hmac.compare_digest(token, expected)):
            raise ScannerError("批准令牌不匹配，文件或保护状态可能已变化；请重新 plan 并核对", 5)
        with self.db.conn:
            for source in self.config["sources"]:
                self._replace(source)
            self.db.conn.execute("DELETE FROM guard_hold WHERE id=1")
        return {"enabled": self.policy["enabled"], "blocked": False, "latched": False,
                "approved": True, "approved_sources": [s["name"] for s in self.config["sources"]]}

    def status(self):
        hold = self.hold()
        return {"enabled": self.policy["enabled"], "latched": hold is not None, "hold": hold}
