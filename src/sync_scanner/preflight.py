"""Offline deployment checks. Never creates state, uploads, or lists remotes."""

import configparser
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from .db import Manifest
from .errors import ScannerError
from .rclone import Rclone
from .scanner import _open_root, require_safe_filesystem


def doctor(config, destinations):
    checks, warnings = [], []
    result = {"checks": checks, "warnings": warnings, "exit_code": 0}

    def check(name, action):
        try:
            detail = action()
            checks.append({"name": name, "ok": True, "detail": detail})
        except (ScannerError, OSError, sqlite3.DatabaseError, subprocess.SubprocessError) as exc:
            checks.append({"name": name, "ok": False, "detail": str(exc)})
            result["exit_code"] = 4

    def runtime():
        if sys.version_info < (3, 8) or sqlite3.sqlite_version_info < (3, 24):
            raise ScannerError("需要 Python >=3.8、SQLite >=3.24（UPSERT 支持）")
        return "Python %s；SQLite %s" % (sys.version.split()[0], sqlite3.sqlite_version)

    check("runtime", runtime)
    check("safe_filesystem", lambda: require_safe_filesystem() or "支持目录描述符和不跟随符号链接的扫描")
    transport = Rclone(config)

    def rclone():
        transport.validate()
        value = subprocess.run([transport.executable, "version", "--config", os.devnull],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=transport.environment, timeout=10, universal_newlines=True)
        if value.returncode:
            raise ScannerError("rclone version 失败；请检查二进制架构与执行权限")
        version = value.stdout.splitlines()[0] if value.stdout else ""
        if not version.startswith("rclone v"):
            raise ScannerError("无法识别 rclone 版本输出")
        if version != "rclone v1.76.0":
            warnings.append("当前 %s；本项目集成测试固定使用 v1.76.0" % version)
        return version

    check("rclone", rclone)

    def remotes():
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with open(config["general"]["rclone_config"], encoding="utf-8") as stream:
                parser.read_file(stream)
        except (configparser.Error, UnicodeError):
            raise ScannerError("无法解析 rclone 配置")
        for dest in destinations:
            remote = dest["remote"]
            if not parser.has_section(remote) or parser.get(remote, "type", fallback="") != "webdav":
                raise ScannerError("目的地 %s 未找到 type=webdav 的 remote 定义" % dest["name"])
            if not parser.get(remote, "url", fallback="").startswith(("http://", "https://")):
                raise ScannerError("目的地 %s 缺少有效 WebDAV URL" % dest["name"])
        return "%d 个目的地 / %d 个 WebDAV remote 配置完整（未验证网络、凭据有效性及远端目录）" % (len(destinations), len({d["remote"] for d in destinations}))

    check("remotes", remotes)
    for source in config["sources"]:
        def readable(source=source):
            fd = _open_root(source["root"])
            try:
                with os.scandir(fd) as entries:
                    next(entries, None)
            finally:
                os.close(fd)
            return "源目录可打开并列举；完整子目录检查在 plan 执行"
        check("source:" + source["name"], readable)

    for key in ("db", "log_dir", "lock"):
        def writable(key=key):
            target = Path(config["general"][key])
            ancestor = target if key == "log_dir" else target.parent
            while not ancestor.exists():
                ancestor = ancestor.parent
            if not ancestor.is_dir() or not os.access(str(ancestor), os.W_OK | os.X_OK):
                raise ScannerError("运行用户不能写入 %s 的现有父目录" % key)
            if key != "log_dir" and target.exists() and not os.access(str(target), os.R_OK | os.W_OK):
                raise ScannerError("运行用户不能读写 %s" % key)
            return "现有路径权限检查通过（未写入测试文件）"
        check("state:" + key, writable)

    if Path(config["general"]["db"]).exists():
        def manifest():
            db = Manifest(config["general"]["db"], readonly=True)
            try:
                return "账本可只读打开；schema %d" % db.schema_version
            finally:
                db.close()
        check("manifest", manifest)
    else:
        warnings.append("尚无账本；下一步执行 init → adopt --mode remote → plan，adopt 会验证共有文件的路径映射")
    for key in ("rotation", "change_guard", "retry"):
        if not config[key]["enabled"]:
            warnings.append("%s 未启用；正式轮换备份建议在配置中显式启用" % key)
    result["note"] = "只完成本地预检；远端路径和访问权限需用 parity/adopt 验证，首次 run 建议使用小预算"
    return result
