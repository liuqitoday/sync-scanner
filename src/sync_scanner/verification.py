"""Sampled remote verification and optional content download checks."""

import hashlib
import os

from .domain import unchanged
from .errors import ScannerError
from .identity import fingerprint
from .scanner import safe_open, safe_stat


def hash_file(root, rel_path):
    digest = hashlib.sha256()
    with safe_open(root, rel_path) as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def verify(service, destinations, sample, downloads):
    result = {"destinations": {}, "exit_code": 0}
    for dest in destinations:
        report = {"checked": 0, "passed": 0, "failed": 0, "downloaded": 0, "errors": []}
        for mapping in dest["maps"]:
            source = service.sources[mapping["source"]]
            sid, did = service.db.ids(source["name"], dest["name"])
            sig = fingerprint(service.config, source, dest, mapping)
            rows = service.db.conn.execute("""SELECT f.rel_path,u.size,u.mtime_ns,f.inode FROM upload u JOIN file f ON f.id=u.file_id
              WHERE f.source_id=? AND f.present=1 AND u.dest_id=? AND u.fingerprint=? AND u.status='ok'
              ORDER BY random() LIMIT ?""", (sid, did, sig, sample)).fetchall()
            if not rows:
                report["failed"] += 1
                report["errors"].append("%s 没有可校验的已上传记录" % source["name"])
            for row in rows:
                report["checked"] += 1
                try:
                    remote = service.transport.stat(dest, mapping, row["rel_path"])
                    if remote is None or remote.get("IsDir", False) or remote.get("Size") != row["size"]:
                        raise ScannerError("远端不存在或 size 不符", 1)
                    if report["downloaded"] < downloads:
                        before = safe_stat(source["root"], row["rel_path"])
                        if not unchanged(before, row):
                            raise ScannerError("本地文件已变化，不能用它校验旧备份", 1)
                        target = service.artifacts.path("verify-download.tmp")
                        try:
                            service.transport.download(dest, mapping, row["rel_path"], target)
                            local_hash = hash_file(source["root"], row["rel_path"])
                            remote_hash = hash_file(os.path.dirname(target), os.path.basename(target))
                            if local_hash != remote_hash or not unchanged(safe_stat(source["root"], row["rel_path"]), row):
                                raise ScannerError("下载文件 SHA-256 不符或校验期间本地发生变化", 1)
                            report["downloaded"] += 1
                        finally:
                            if os.path.exists(target):
                                os.unlink(target)
                    report["passed"] += 1
                except ScannerError as exc:
                    report["failed"] += 1
                    if len(report["errors"]) < 20:
                        report["errors"].append("%s: %s" % (row["rel_path"], exc))
        result["destinations"][dest["name"]] = report
        if report["failed"]:
            result["exit_code"] = 1
    return result
