"""Command line entry point; all read-only work takes a separate code path."""

import argparse
import json
import os
import signal
import sqlite3
import sys
import time

from .config import load_config, parse_duration, parse_size
from .db import Manifest
from .errors import ConfigError, ScannerError
from .rclone import Rclone
from .runtime import RunArtifacts, RunLock
from .service import Service
from .rotation import select_for_command
from .scanner import require_safe_filesystem
from .outcome import result_outcome, scheduler_exit


def positive(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("需要正整数")
    if number <= 0:
        raise argparse.ArgumentTypeError("需要正整数")
    return number


def nonnegative(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("需要非负整数")
    if number < 0:
        raise argparse.ArgumentTypeError("需要非负整数")
    return number


def parser():
    root = argparse.ArgumentParser(prog="sync-scanner", description="本地账本驱动的 WebDAV 增量上传工具")
    root.add_argument("-c", "--config", default="config.json", help="JSON 配置文件")
    root.add_argument("--json", action="store_true", help="输出合法 JSON")
    root.add_argument("--plan", action="store_true", dest="preview", help="执行只读预演")
    subcommands = root.add_subparsers(dest="command")
    web = subcommands.add_parser("web", help="启动轻量状态与配置页面")
    web.add_argument("-c", "--config", default=argparse.SUPPRESS)
    web.add_argument("--host", default="127.0.0.1", help="监听 IPv4 地址；局域网访问可设 0.0.0.0")
    web.add_argument("--port", type=positive, default=8787)
    web.add_argument("--token-file", help="访问口令文件，默认 config.json.web-token；首次自动生成")
    web.add_argument("--read-only", action="store_true", help="禁用页面配置保存")
    for name, help_text in (("init", "创建 manifest 和运行目录"), ("scan", "只扫描本地元数据"),
                            ("parity", "抽样验证远端路径映射"), ("adopt", "只读接管已有远端文件"),
                            ("plan", "只读预演待传清单"), ("run", "增量上传"),
                            ("verify", "抽样校验已上传数据"), ("status", "显示账本状态"),
                            ("doctor", "部署前本地检查，不上传、不连接远端、不写账本"),
                            ("retry-reset", "重置指定目的地的重试计数，不上传、不解除异常暂停"),
                            ("approve-changes", "核对预演令牌后接受当前变更并解除暂停，不上传")):
        command = subcommands.add_parser(name, help=help_text)
        command.add_argument("-c", "--config", default=argparse.SUPPRESS)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name not in ("init", "scan", "approve-changes"):
            command.add_argument("--dest", metavar="NAME")
        if name in ("adopt", "parity", "verify"):
            command.add_argument("--sample", type=positive, default=100 if name == "verify" else 200)
        if name == "adopt":
            command.add_argument("--mode", choices=("remote", "assume", "cloud-sync"), default="remote")
            command.add_argument("--cloudsync-dir", default="/volume1/@cloudsync",
                                 help="Cloud Sync 数据目录（cloud-sync 模式）")
            command.add_argument("--cloudsync-session", action="append", default=[],
                                 metavar="SOURCE=SESSION",
                                 help="显式指定某个源的 Cloud Sync session，例如 homes=9")
        if name == "verify":
            command.add_argument("--download", type=nonnegative, default=0)
        if name in ("plan", "run"):
            command.add_argument("--limit", type=nonnegative, default=0)
        if name == "run":
            command.add_argument("--dry-run", "--plan", action="store_true", dest="dry_run")
            command.add_argument("--max-transfer")
            command.add_argument("--max-duration")
            command.add_argument("--exit-policy", choices=("native", "off", "failure", "issues"), default="native",
                                 help="调度退出策略：native 原始退出码；off 忽略业务结果；failure 仅失败/需介入；issues 包含所有未完成项")
        if name == "approve-changes":
            command.add_argument("--token", required=True, help="最近一次 plan/run 输出的变更批准令牌")
        if name == "retry-reset":
            command.add_argument("--all", action="store_true", help="显式重置全部目的地；与 --dest 二选一")
    return root


def _print(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    print("%s: %s (exit %s)" % (result.get("command", "sync-scanner"), result.get("status", "error"), result["exit_code"]))
    if result.get("outcome"):
        names = {"success": "已完成", "skipped": "无待办", "partial": "部分完成", "failed": "失败"}
        print("  结果=%s 级别=%s 调度退出码=%s" %
              (names[result["outcome"]], result["severity"], result["process_exit_code"]))
    if result.get("error"):
        print(result["error"])
    rotation = result.get("rotation", {})
    if rotation.get("enabled"):
        print("  rotation: date=%s scheduled=%s selection=%s selected=%s" %
              (rotation["date"], rotation["scheduled_destination"], rotation["selection"],
               ",".join(rotation["selected_destinations"])))
    if result.get("last_run"):
        last = result["last_run"]
        print("  last_run=%s command=%s status=%s uploaded=%s bytes=%s" %
              (last["id"], last["command"], last["status"], last["uploaded_count"], last["uploaded_bytes"]))
    for name, source in result.get("sources", {}).items():
        print("  %s: files=%d skipped=%d errors=%d elapsed=%.3fs" %
              (name, source.get("files", 0), source.get("skipped", 0), source.get("errors", 0), source.get("elapsed", 0)))
    for name, dest in result.get("destinations", {}).items():
        fields = ("planned", "uploaded", "bytes", "retries", "pending", "ok", "missing", "deleted",
                  "deletable", "delete_failed", "delete_deferred", "delete_skipped", "checked", "passed",
                  "failed", "deferred", "remote_only", "blocked", "retry_waiting", "retry_stopped", "retry_batches")
        print("  %s: %s" % (name, " ".join("%s=%s" % (key, dest[key]) for key in fields if key in dest)))
        for path in dest.get("files", []):
            print("    %s/%s (%s bytes; %s)" % (path["source"], path["path"], path["size"], path["reason"]))
        for path in dest.get("delete_files", []):
            print("    DELETE %s/%s (%s bytes)" % (path["source"], path["path"], path["size"]))
        for source, detail in dest.get("sources", {}).items():
            if "matched" in detail:
                print("    %s: matched=%s local_only=%s remote_only=%s size_mismatch=%s" %
                      (source, detail["matched"], detail["local_only"], detail["remote_only"], detail["size_mismatch"]))
            for error in detail.get("errors", []):
                print("    %s: %s" % (source, error))
        for error in dest.get("errors", []):
            print("    %s" % error)
        gate = dest.get("retry_destination", {})
        if gate.get("state") in ("waiting", "stopped"):
            print("    destination retry: %s next=%s reason=%s" % (gate["state"], gate["next_retry_at"], gate["reason"]))
        for item in dest.get("retry_files", []):
            print("    retry %s/%s: %s attempts=%s next=%s %s" % (item["source"], item["path"], item["state"], item["attempts"], item["next_retry_at"], item["reason"]))
    for item in result.get("checks", []):
        print("  %s: %s" % (item["name"], item["detail"]))
    for warning in result.get("warnings", []):
        print("  WARNING: %s" % warning)
    guard = result.get("change_guard", {})
    if guard.get("blocked") or guard.get("latched"):
        print("  UPLOAD PAUSED: 异常变更保护已阻止上传")
    for name, detail in guard.get("sources", {}).items():
        print("  guard %s: baseline=%d changed=%d missing=%d new=%d affected=%.2f%%" %
              (name, detail["baseline_files"], detail["changed"], detail["missing"], detail["new"], detail["ratio"] * 100))
        for sample in detail.get("sample", []):
            print("    %s: %s" % (sample["reason"], sample["path"]))
    for reason in guard.get("reasons", []):
        print("    %s" % reason)
    if guard.get("approval_token"):
        print("  approval_token: %s （仅在核对这些变更确属正常后用于 approve-changes --token）" % guard["approval_token"])
    if result.get("note"):
        print(result["note"])
    if result.get("log_dir"):
        print("  logs: %s" % result["log_dir"])


def _cloud_sync_overrides(args, config, destinations):
    """Validate session identities before opening any manifest or run logs."""
    specifications = getattr(args, "cloudsync_session", ())
    if not specifications:
        return {}
    if args.mode != "cloud-sync":
        raise ConfigError("--cloudsync-session 仅用于 adopt --mode cloud-sync")
    if len(destinations) != 1:
        raise ConfigError("显式指定 Cloud Sync 会话时必须用 --dest 选择一个目的地，避免复用其他网盘的索引")
    source_names = {source["name"] for source in config["sources"]}
    mapped_sources = {mapping["source"] for mapping in destinations[0]["maps"]}
    overrides = {}
    for specification in specifications:
        source, separator, value = specification.partition("=")
        if not separator or not value or not value.isascii() or not value.isdecimal():
            raise ConfigError("--cloudsync-session 必须是 SOURCE=SESSION，SESSION 为 ASCII 正整数，例如 local=9")
        significant = value.lstrip("0")
        if not significant or len(significant) > 19 or int(significant) > 9223372036854775807:
            raise ConfigError("--cloudsync-session 的 SESSION 必须在 1 到 2^63-1 之间")
        if source not in source_names:
            raise ConfigError("--cloudsync-session 引用了未知 source: %s" % source)
        if source not in mapped_sources:
            raise ConfigError("--cloudsync-session 的 source 必须映射到所选目的地: %s" % source)
        if source in overrides:
            raise ConfigError("--cloudsync-session 的 source 不能重复: %s" % source)
        overrides[source] = int(significant)
    return overrides


def execute(args, started):
    config = load_config(args.config)
    if args.command == "web":
        from .web import serve
        return serve(args, config)
    command = "plan" if args.preview or (args.command == "run" and args.dry_run) else args.command
    if command != "run" and getattr(args, "exit_policy", "native") != "native":
        raise ConfigError("--exit-policy 仅用于实际 run，不能与 --plan / --dry-run 合用")
    if command is None:
        raise ConfigError("请指定命令，例如 init / plan / run")
    dests, rotation = select_for_command(config, command, getattr(args, "dest", None))
    cloud_sync_sessions = _cloud_sync_overrides(args, config, dests)
    if command == "retry-reset" and bool(args.dest) == bool(args.all):
        raise ConfigError("retry-reset 必须显式指定 --dest NAME 或 --all，且不能同时使用")
    if command == "doctor":
        from .preflight import doctor
        result = doctor(config, dests)
        result.update(command=command, rotation=rotation)
        return result
    if command == "run":
        if args.max_transfer is not None and parse_size(args.max_transfer) <= 0:
            raise ConfigError("--max-transfer 必须大于 0")
        if args.max_duration is not None and parse_duration(args.max_duration) <= 0:
            raise ConfigError("--max-duration 必须大于 0")
    if command == "verify" and args.download > args.sample:
        raise ConfigError("--download 不得大于 --sample")
    if command in ("scan", "parity", "adopt", "plan", "run", "verify", "approve-changes"):
        require_safe_filesystem()
    if command in ("plan", "status"):
        db = Manifest(config["general"]["db"], readonly=True)
        try:
            service = Service(config, db)
            result = service.plan(dests, getattr(args, "limit", 0)) if command == "plan" else service.status(dests)
            result["command"] = command
            result["rotation"] = rotation
            return result
        finally:
            db.close()
    general = config["general"]
    with RunLock(general["lock"], general["stale_lock_seconds"]) as lock:
        # A web edit may finish while this process waits to acquire its lock.
        refreshed = load_config(args.config)
        if any(refreshed["general"][key] != general[key] for key in ("db", "lock")):
            raise ConfigError("获取锁期间状态路径发生变化，请重新执行命令")
        config, general = refreshed, refreshed["general"]
        dests, rotation = select_for_command(config, command, getattr(args, "dest", None))
        cloud_sync_sessions = _cloud_sync_overrides(args, config, dests)
        db = Manifest(general["db"], create=command == "init", wait_for_readers=30)
        run_id = None
        artifacts = None
        try:
            rebind = command == "adopt" and args.mode == "remote"
            # An explicit full remote adoption may replace evidence only for
            # its selected destinations. Other legacy approvals must survive.
            sync_config = dict(config, destinations=dests) if rebind else config
            db.sync_config(sync_config, allow_legacy_rebind=rebind)
            logs = db.running_batch_logs()
            artifacts = RunArtifacts(general["log_dir"], general["log_keep"], logs)
            transport = None
            if command in ("parity", "adopt", "run", "verify"):
                transport = Rclone(config, lock_fds=(lock.fd, db.fd))
                transport.validate()
            service = Service(config, db, transport, artifacts)
            run_id = db.start_run(command)
            phase = {"scan": "scanning", "adopt": "adopting", "parity": "checking", "verify": "verifying",
                     "approve-changes": "approving", "retry-reset": "resetting"}.get(command, "starting")
            artifacts.progress(phase, command=command, run_id=run_id,
                               destinations=[d["name"] for d in dests])
            if command == "init":
                result = {"exit_code": 0}
            elif command == "scan":
                result = service.scan(dests)
            elif command == "parity":
                result = service.parity(dests, args.sample)
            elif command == "adopt":
                result = service.adopt(dests, args.mode, args.sample,
                                       args.cloudsync_dir, cloud_sync_sessions)
            elif command == "run":
                result = service.run(dests, run_id, started, args.max_transfer, args.max_duration)
            elif command == "approve-changes":
                result = service.approve_changes(args.token)
            elif command == "retry-reset":
                result = service.retry_reset(dests)
            else:
                result = service.verify(dests, args.sample, args.download)
            if lock.recovered:
                result.setdefault("warnings", []).append("已接管" + lock.recovery_reason)
        except (ScannerError, OSError, sqlite3.DatabaseError, KeyboardInterrupt) as exc:
            result = error_result(exc)
        finally:
            try:
                if "result" in locals():
                    result.update({"command": command, "run_id": run_id,
                                   "rotation": rotation,
                                   "elapsed": round(time.monotonic() - started, 3),
                                   "finished_at": time.time(), "started_at": time.time() - (time.monotonic() - started)})
                    result["status"] = {0: "ok", 5: "paused", 8: "budget_exhausted"}.get(result["exit_code"], "failed")
                    finalize_result(result, getattr(args, "exit_policy", "native"))
                    if artifacts:
                        result["log_dir"] = str(artifacts.run_dir)
                        try:
                            artifacts.write_summary(result)
                        except OSError as exc:
                            # A missing/full log disk must not skip the ledger
                            # finalization or lose the completed upload counts.
                            result.setdefault("warnings", []).append("运行摘要或日志写入失败: %s" % exc)
                            result["error"] = "运行摘要或日志写入失败，请检查日志目录和剩余空间"
                            if result["exit_code"] in (0, 8):
                                result.update(exit_code=4, status="failed")
                            finalize_result(result, getattr(args, "exit_policy", "native"))
                            artifacts.progress("finished", status=result["status"], exit_code=result["exit_code"])
                    if run_id is not None:
                        db.finish_run(run_id, result)
            finally:
                # Also release the manifest if summary/commit finalization
                # fails, so a handled local error cannot leave a live writer.
                db.close()
        return result


def error_result(exc):
    if isinstance(exc, KeyboardInterrupt):
        return {"exit_code": 1, "error": "运行被中断；已确认成功的记录可在下次 run/scan 恢复"}
    if isinstance(exc, ScannerError):
        return {"exit_code": exc.code, "error": str(exc)}
    if isinstance(exc, sqlite3.DatabaseError):
        return {"exit_code": 4, "error": "manifest 数据库损坏、被占用或结构无效；拒绝自动重建"}
    return {"exit_code": 4, "error": "本地文件系统错误: %s" % exc}


def finalize_result(result, policy="native"):
    result.update(result_outcome(result))
    result["exit_policy"] = policy
    result["process_exit_code"] = scheduler_exit(result, policy)


def main(argv=None):
    args = parser().parse_args(argv)
    started = time.monotonic()
    previous_umask = os.umask(0o077)
    old_handler = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    try:
        try:
            result = execute(args, started)
        except (ScannerError, OSError, sqlite3.DatabaseError, KeyboardInterrupt) as exc:
            result = error_result(exc)
        result.setdefault("command", args.command or "plan")
        result.setdefault("elapsed", round(time.monotonic() - started, 3))
        result.setdefault("status", {0: "ok", 5: "paused", 8: "budget_exhausted"}.get(result["exit_code"], "failed"))
        policy = getattr(args, "exit_policy", "native") if args.command == "run" and not args.preview and not args.dry_run else "native"
        if "process_exit_code" not in result:
            finalize_result(result, policy)
        _print(result, args.json)
        return result["process_exit_code"]
    finally:
        os.umask(previous_umask)
        signal.signal(signal.SIGTERM, old_handler)


if __name__ == "__main__":
    sys.exit(main())
