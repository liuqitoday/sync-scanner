"""Classify existing run counters and adapt scheduler exits without any I/O."""


def _reports(value):
    if isinstance(value, dict):
        return (report for report in value.values() if isinstance(report, dict))
    return ()


def _count(report, key):
    value = report.get(key, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def result_outcome(result):
    """Use final aggregate counters, never historical error text or file lists.

    Work is bounded by the number of configured sources and destinations.
    Missing fields in older summaries are treated conservatively; incomplete
    activity records do not acquire a fabricated outcome.
    """
    code = result.get("exit_code")
    if not isinstance(code, int) or isinstance(code, bool):
        status = result.get("status")
        code = {"ok": 0, "failed": 1, "paused": 5, "budget_exhausted": 8,
                "interrupted": 1}.get(status) if isinstance(status, str) else None
    if code is None:
        return {}
    if result.get("command") in ("plan", "status", "doctor"):
        return {"outcome": "success" if code == 0 else "failed", "severity": "info" if code == 0 else "error"}
    completed = _count(result, "recovered")
    planned = remaining = 0
    issues = intervention = False
    for report in _reports(result.get("sources")):
        issues |= bool(_count(report, "errors") or _count(report, "errors_count"))
    for report in _reports(result.get("destinations")):
        completed += _count(report, "uploaded") + _count(report, "deleted") + _count(report, "passed")
        planned += _count(report, "planned") + _count(report, "deletable")
        remaining += _count(report, "remaining") + _count(report, "delete_deferred") + _count(report, "delete_skipped")
        gate = report.get("retry_destination")
        gate_state = gate.get("state") if isinstance(gate, dict) else None
        intervention |= bool(_count(report, "retry_stopped") or report.get("blocked") is True or gate_state == "stopped")
        issues |= bool(_count(report, "failed") or _count(report, "delete_failed")
                       or _count(report, "retry_waiting") or gate_state == "waiting")
    if code not in (0, 1, 8) or result.get("error") or result.get("status") == "interrupted":
        return {"outcome": "failed", "severity": "error"}
    if code == 8:
        outcome = "partial"
    elif code == 1 or issues or intervention:
        outcome = "partial" if completed else "failed"
    elif remaining:
        outcome = "partial"
    elif result.get("command") == "run" and not planned and not completed:
        # Only full run summaries prove that the operation had no work.
        reports = result.get("destinations")
        known_empty = isinstance(reports, dict) and bool(reports) and all(
            isinstance(report, dict) and report.get("planned") == 0 and "deletable" in report
            for report in reports.values())
        outcome = "skipped" if known_empty else "success"
    else:
        outcome = "success"
    severity = "info"
    if outcome == "failed" or intervention:
        severity = "error"
    elif issues or code == 1:
        severity = "warning"
    return {"outcome": outcome, "severity": severity}


def scheduler_exit(result, policy):
    """Project severity onto a scheduler exit without changing the run result."""
    code = result["exit_code"]
    if policy == "native":
        return code
    if result.get("error"):
        return code
    # Configuration, lock, filesystem and protection failures are scheduler
    # failures in every mode. A quiet policy must not hide an unsafe run.
    if code not in (0, 1, 8):
        return code
    if policy == "off":
        return 0
    notify = (result["severity"] == "error"
              or (policy == "issues" and result.get("outcome") in ("partial", "failed")))
    if notify:
        return code if code not in (0, 8) else 1
    return 0
