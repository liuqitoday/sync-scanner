"""Calendar-based rotation; retries never advance a persistent cursor."""

from datetime import date, datetime, timedelta, timezone

from .errors import ConfigError


def select_for_command(config, command, requested=None, now=None):
    destinations = config["destinations"]
    chosen = [d for d in destinations if requested is None or d["name"] == requested]
    if not chosen:
        raise ConfigError("未知 destination: %s" % requested)
    rotation = config.get("rotation", {})
    report = {"enabled": rotation.get("enabled", False), "selection": "explicit" if requested else "all"}
    if report["enabled"]:
        offset = rotation["utc_offset"]
        minutes = (int(offset[1:3]) * 60 + int(offset[4:])) * (-1 if offset[0] == "-" else 1)
        zone = timezone(timedelta(minutes=minutes))
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ConfigError("轮换时钟必须包含时区")
        today = current.astimezone(zone).date()
        elapsed_days = (today - date.fromisoformat(rotation["start_date"])).days
        order = rotation["destinations"]
        scheduled = order[elapsed_days % len(order)] if elapsed_days >= 0 else None
        report.update({"date": today.isoformat(), "utc_offset": offset,
                       "start_date": rotation["start_date"], "order": order,
                       "scheduled_destination": scheduled})
        if command in ("plan", "run") and requested is None:
            if scheduled is None:
                raise ConfigError("尚未到 rotation.start_date；请核对起始日期和系统时间")
            chosen = [d for d in destinations if d["name"] == scheduled]
            report["selection"] = "daily"
    report["selected_destinations"] = [d["name"] for d in chosen]
    return chosen, report


def remaining_day(config, timestamp):
    """Do not let an upload or retry continue into another rotation day."""
    rotation = config.get("rotation", {})
    if not rotation.get("enabled"):
        return float("inf")
    offset = rotation["utc_offset"]
    minutes = (int(offset[1:3]) * 60 + int(offset[4:])) * (-1 if offset[0] == "-" else 1)
    zone = timezone(timedelta(minutes=minutes))
    current = datetime.fromtimestamp(timestamp, zone)
    midnight = datetime.combine(current.date() + timedelta(days=1), datetime.min.time(), zone)
    return (midnight - current).total_seconds()
