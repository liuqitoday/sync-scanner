"""Maintenance commands that rescan or reset local control state only."""


def scan(service, destinations):
    recovered = service.recover()
    stats = service.db.observe(service.config["sources"])
    result = {"sources": stats, "recovered": recovered,
              "exit_code": 1 if any(source["errors"] for source in stats.values()) else 0,
              "warnings": [warning for source in stats.values() for warning in source["warnings"]]}
    result.update(service.db.scan_changes())
    result["missing_count"] = service.missing_count(destinations)
    service.db.persist_observation(service.config["sources"])
    result["change_guard"] = service.change_guard.evaluate(stats)
    if result["change_guard"]["blocked"]:
        result["exit_code"] = 5
    return result


def approve_changes(service, token):
    stats = service.db.observe(service.config["sources"])
    report = service.change_guard.approve(stats, token)
    return {"sources": stats, "change_guard": report, "exit_code": 0,
            "note": "已更新异常检查的元数据基准并解除暂停；没有上传文件或修改任何目的地的备份记录"}


def retry_reset(service, destinations):
    service.recover()
    return service.retry.reset(destinations)
