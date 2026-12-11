"""Strict JSON configuration loading; this module never creates files."""

import json
import math
import os
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from .errors import ConfigError
from .limits import DESTINATION_LIMIT_KEYS
from .paths import is_safe_relative_path, is_safe_remote_base


DEFAULT_EXCLUDES = ("@eaDir", "#recycle", "@tmp", "@synoconfd", ".stfolder")
DEFAULT_GENERAL = {
    "bwlimit": "2M",
    "transfers": 1,
    "checkers": 2,
    "tpslimit": 0.5,
    "max_transfer": "20G",
    "max_duration": "4h",
    "stale_lock_seconds": 21600,
    "log_keep": 30,
    "retries": 1,
    "low_level_retries": 5,
    "timeout": "5m",
    "contimeout": "30s",
    "batch_size": 100,
    "upload_order": "path",
    "blacklist": [],
    "max_file_size": None,
    "missing_policy": "keep",
}
DEFAULT_CHANGE_GUARD = {
    "enabled": False,
    "max_affected_files": 1000,
    "max_affected_ratio": 0.10,
    "min_affected_files": 20,
}
DEFAULT_RETRY = {
    "enabled": False,
    "max_attempts": 6,
    "initial_delay": "1m",
    "max_delay": "1h",
    "multiplier": 2,
    "jitter": 0.2,
    "wait_in_run": True,
}
_PATH_KEYS = ("db", "log_dir", "lock", "rclone", "rclone_config")
_NAME = re.compile(r"^[\w][\w .-]*$", re.UNICODE)
_SIZE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE]?)(?:I?B)?$", re.I)
_DURATION_PART = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h|d|w)")
_DURATION_UNITS = {
    "ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3,
    "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800,
}


def parse_size(value):
    """Parse a nonnegative byte count (K/M/G suffixes mean powers of 1024)."""
    if isinstance(value, bool):
        raise ConfigError("大小必须是字节数或类似 20G 的字符串")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        match = _SIZE.fullmatch(value.strip())
        if not match:
            raise ConfigError("大小格式无效，应使用字节数或 500K / 2M / 20G")
        try:
            result_decimal = Decimal(match.group(1)) * (1024 ** (" KMGTPE".index(match.group(2).upper())))
        except (InvalidOperation, ValueError):
            raise ConfigError("大小格式无效")
        if result_decimal != result_decimal.to_integral_value():
            raise ConfigError("大小必须表示整数个字节")
        result = int(result_decimal)
    else:
        raise ConfigError("大小必须是整数或字符串")
    if result < 0 or result > 9223372036854775807:
        raise ConfigError("大小必须在 0 到 2^63-1 字节之间")
    return result


def parse_duration(value):
    """Parse nonnegative seconds or an rclone-style duration such as 1h30m."""
    if isinstance(value, bool):
        raise ConfigError("时长必须是秒数或类似 4h 的字符串")
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except OverflowError:
            raise ConfigError("时长过大")
    elif isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
            result = float(text)
        else:
            offset = 0
            result = 0.0
            for match in _DURATION_PART.finditer(text):
                if match.start() != offset:
                    raise ConfigError("时长格式无效，应使用 30s / 5m / 4h")
                result += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
                offset = match.end()
            if not text or offset != len(text):
                raise ConfigError("时长格式无效，应使用 30s / 5m / 4h")
    else:
        raise ConfigError("时长必须是数字或字符串")
    if not math.isfinite(result) or result < 0:
        raise ConfigError("时长必须是有限的非负秒数")
    return result


def _object(value, label):
    if not isinstance(value, dict):
        raise ConfigError("{} 必须是 JSON 对象".format(label))
    return value


def _keys(value, allowed, label):
    unknown = set(value) - set(allowed)
    if unknown:
        raise ConfigError("{} 包含未知选项: {}".format(label, ", ".join(sorted(unknown))))


def _text(value, label, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ConfigError("{} 必须是非空字符串".format(label), label)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError("{} 不能包含控制字符".format(label), label)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ConfigError("{} 必须是有效 UTF-8 文本".format(label), label)
    return value


def _name(value, label):
    value = _text(value, label)
    if not _NAME.fullmatch(value) or value.rstrip() != value:
        raise ConfigError("{} 只能包含字母、数字、空格、下划线、点和连字符，且必须以字母或数字开头".format(label))
    return value


def _local_path(value, base, label):
    value = _text(value, label)
    if ".." in value.replace(os.sep, "/").split("/"):
        raise ConfigError("{} 不能包含 .. 路径段".format(label))
    value = os.path.expanduser(value)
    if not os.path.isabs(value):
        value = os.path.join(base, value)
    return os.path.abspath(value)


def _patterns(value, label):
    if not isinstance(value, list):
        raise ConfigError("{} 必须是 glob 字符串数组".format(label))
    result = []
    for pattern in value:
        pattern = _text(pattern, label)
        if ".." in pattern.split("/") or pattern == "/":
            raise ConfigError("{} 包含无效的 glob 路径".format(label))
        if pattern not in result:
            result.append(pattern)
    return result


def _relative_paths(value, label):
    """Validate an exact, source-relative blacklist path list.

    Blacklist entries are deliberately exact paths rather than globs: they are
    compared in SQL against ``observed.rel_path`` so the same filter applies to
    plan, run, retry summaries and the status page without changing the source
    identity (and therefore without invalidating parity/adopt).
    """
    if not isinstance(value, list):
        raise ConfigError("{} 必须是相对路径字符串数组".format(label), label)
    result = []
    for item in value:
        path = _text(item, label)
        if "\\" in path or not is_safe_relative_path(path):
            raise ConfigError("{} 只能包含精确的源相对文件路径: {}".format(label, path), label)
        if path not in result:
            result.append(path)
    return result


def _integer(value, label, minimum=1):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError("{} 必须是大于等于 {} 的整数".format(label, minimum), label)


def _boolean(value, label):
    if not isinstance(value, bool):
        raise ConfigError("{} 必须是 true 或 false".format(label), label)


def _rotation(value, destinations):
    value = dict(_object(value, "rotation"))
    _keys(value, ("enabled", "start_date", "utc_offset", "destinations"), "rotation")
    result = {"enabled": False, "start_date": None, "utc_offset": "+08:00",
              "destinations": [d["name"] for d in destinations]}
    result.update(value)
    _boolean(result["enabled"], "rotation.enabled")
    if result["start_date"] is not None:
        try:
            parsed = date.fromisoformat(result["start_date"])
            if parsed.isoformat() != result["start_date"]:
                raise ValueError()
        except (ValueError, TypeError):
            raise ConfigError("rotation.start_date 必须是 YYYY-MM-DD 日期", "rotation.start_date")
    elif result["enabled"]:
        raise ConfigError("启用轮换时必须指定固定的 rotation.start_date", "rotation.start_date")
    offset = result["utc_offset"]
    if not isinstance(offset, str) or not re.fullmatch(r"[+-](?:0[0-9]|1[0-4]):[0-5][0-9]", offset):
        raise ConfigError("rotation.utc_offset 必须是 +08:00 这样的固定 UTC 时差", "rotation.utc_offset")
    if int(offset[1:3]) == 14 and offset[4:] != "00":
        raise ConfigError("rotation.utc_offset 不能超过 14 小时", "rotation.utc_offset")
    names = result["destinations"]
    valid_names = {d["name"] for d in destinations}
    if (not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names)
            or len(set(names)) != len(names) or set(names) != valid_names):
        raise ConfigError("rotation.destinations 必须按轮换顺序列出全部目的地，每个名称恰好一次", "rotation.destinations")
    return result


def _change_guard(value):
    value = _object(value, "change_guard")
    _keys(value, DEFAULT_CHANGE_GUARD, "change_guard")
    result = dict(DEFAULT_CHANGE_GUARD)
    result.update(value)
    _boolean(result["enabled"], "change_guard.enabled")
    _integer(result["max_affected_files"], "change_guard.max_affected_files", minimum=0)
    _integer(result["min_affected_files"], "change_guard.min_affected_files")
    ratio = result["max_affected_ratio"]
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
        raise ConfigError("change_guard.max_affected_ratio 必须是 0 到 1 之间的数字", "change_guard.max_affected_ratio")
    return result


def _positive_limit(parser, value, field):
    try:
        result = parser(value)
    except ConfigError as exc:
        raise ConfigError(str(exc), field) from exc
    if result <= 0:
        raise ConfigError("{} 必须大于 0".format(field), field)
    return result


def _budget_options(options, label):
    for key in (*DESTINATION_LIMIT_KEYS, "max_file_size"):
        if key not in options or (key == "max_file_size" and options[key] is None):
            continue
        parser = parse_size if key in ("max_transfer", "max_file_size", "bwlimit") else parse_duration
        value = options[key]
        amount = _positive_limit(parser, value, label + "." + key)
        # Numeric rclone sizes have option-specific defaults; an explicit byte
        # suffix keeps its interpretation identical to parse_size().
        if key == "bwlimit" and (isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit())):
            options[key] = "{}B".format(amount)


def _retry(value):
    value = _object(value, "retry")
    _keys(value, DEFAULT_RETRY, "retry")
    result = dict(DEFAULT_RETRY)
    result.update(value)
    for key in ("enabled", "wait_in_run"):
        _boolean(result[key], "retry." + key)
    _integer(result["max_attempts"], "retry.max_attempts")
    if result["max_attempts"] > 100:
        raise ConfigError("retry.max_attempts 不能超过 100（包含首次尝试）", "retry.max_attempts")
    initial, maximum = (_positive_limit(parse_duration, result[key], "retry." + key) for key in ("initial_delay", "max_delay"))
    if maximum < initial:
        raise ConfigError("最长基础等待不能短于首次等待", "retry.max_delay")
    for key, lower, upper in (("multiplier", 1, 10), ("jitter", 0, 1)):
        number = result[key]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not lower <= number <= upper:
            raise ConfigError("retry.%s 必须在 %s 到 %s 之间" % (key, lower, upper), "retry." + key)
    return result


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("JSON 包含重复键: {}".format(key))
        result[key] = value
    return result


def decode_config(raw_bytes):
    """Decode strict UTF-8 JSON, rejecting duplicate keys and non-finite numbers."""
    try:
        return json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_duplicate_keys,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigError("配置不是有效 JSON: {}".format(exc))


def configured_blacklist(config):
    """Return the exact source-relative paths excluded from upload work."""
    return tuple(config["general"].get("blacklist", ()))


def load_config(path):
    """Read, validate and normalize a config without probing remote services."""
    config_path = os.path.abspath(os.path.expanduser(os.fspath(path)))
    try:
        with open(config_path, "rb") as handle:
            raw_bytes = handle.read()
    except OSError as exc:
        raise ConfigError("无法读取有效 JSON 配置 {}: {}".format(config_path, exc))
    try:
        config = decode_config(raw_bytes)
    except ConfigError as exc:
        raise ConfigError("无法读取有效 JSON 配置 {}: {}".format(config_path, exc))
    return validate_config(config, config_path)


def _validate_general(value, base):
    """Normalize and validate the general section."""
    general_input = _object(value, "general")
    allowed_general = set(DEFAULT_GENERAL) | set(_PATH_KEYS) | {"hash_on_mtime_change"}
    _keys(general_input, allowed_general, "general")
    general = dict(DEFAULT_GENERAL)
    general.update(general_input)
    for key in _PATH_KEYS:
        if key == "rclone" and key not in general:
            general[key] = "rclone"
        if key == "rclone" and isinstance(general.get(key), str) and "/" not in general[key]:
            general[key] = _text(general[key], "general.rclone")
            if general[key].startswith("-") or general[key] in (".", ".."):
                raise ConfigError("general.rclone 不是有效的可执行文件名")
        else:
            general[key] = _local_path(general.get(key), base, "general." + key)
    for key in ("transfers", "checkers", "stale_lock_seconds", "log_keep", "retries", "low_level_retries", "batch_size"):
        _integer(general[key], "general." + key)
    if general["transfers"] != 1:
        raise ConfigError("v1 要求 general.transfers=1，以限制上传并发")
    if general["retries"] != 1:
        raise ConfigError("v1 要求 general.retries=1，避免 rclone 高层重试重复上传本批已成功文件；失败文件由下一次 run 重试")
    tpslimit = general["tpslimit"]
    try:
        valid_tpslimit = not isinstance(tpslimit, bool) and isinstance(tpslimit, (int, float)) and math.isfinite(tpslimit) and tpslimit > 0
    except OverflowError:
        valid_tpslimit = False
    if not valid_tpslimit:
        raise ConfigError("general.tpslimit 必须是大于 0 的有限数字", "general.tpslimit")
    if general["upload_order"] not in ("path", "size_desc"):
        raise ConfigError("上传顺序必须是 path（按相对路径）或 size_desc（大文件优先）", "general.upload_order")
    general["blacklist"] = _relative_paths(general["blacklist"], "general.blacklist")
    if general["missing_policy"] != "keep":
        raise ConfigError("v1 仅支持 missing_policy=keep，不移动或删除远端文件")
    if "hash_on_mtime_change" in general:
        if general["hash_on_mtime_change"] is not False:
            raise ConfigError("v1 尚不支持 hash_on_mtime_change=true")
    _budget_options(general, "general")
    return general



def _validate_sources(value, base):
    """Normalize source roots and selection rules."""
    source_values = value
    if not isinstance(source_values, list) or not source_values:
        raise ConfigError("sources 必须是非空数组")
    sources = []
    source_names = set()
    source_roots = []
    for source_value in source_values:
        source = dict(_object(source_value, "source"))
        _keys(source, ("name", "root", "include", "exclude"), "source")
        name = _name(source.get("name"), "source.name")
        if name in source_names:
            raise ConfigError("source.name 重复: {}".format(name))
        source_names.add(name)
        source["root"] = _local_path(source.get("root"), base, "source.root")
        resolved_root = os.path.realpath(source["root"])
        for previous in source_roots:
            if os.path.commonpath((resolved_root, previous)) in (resolved_root, previous):
                raise ConfigError("不同 source 的 root 不能重复或相互包含，以免重复上传")
        source_roots.append(resolved_root)
        source["include"] = _patterns(source.get("include", []), "source.include")
        source["exclude"] = list(DEFAULT_EXCLUDES)
        for pattern in _patterns(source_value.get("exclude", []), "source.exclude"):
            if pattern not in source["exclude"]:
                source["exclude"].append(pattern)
        sources.append(source)
    return sources, source_names



def _validate_destinations(value, source_names):
    """Normalize destination mappings and reject overlapping remote roots."""
    destination_values = value
    if not isinstance(destination_values, list) or not destination_values:
        raise ConfigError("destinations 必须是非空数组")
    destinations = []
    destination_names = set()
    remote_targets = {}
    for destination_value in destination_values:
        dest = dict(_object(destination_value, "destination"))
        _keys(dest, ("name", "remote", "maps", "missing_policy", "confirm_delete")
              + DESTINATION_LIMIT_KEYS, "destination")
        name = _name(dest.get("name"), "destination.name")
        if name in destination_names:
            raise ConfigError("destination.name 重复: {}".format(name))
        destination_names.add(name)
        dest["remote"] = _name(dest.get("remote"), "destination.remote")
        dest.setdefault("missing_policy", "keep")
        if dest["missing_policy"] not in ("keep", "delete"):
            raise ConfigError("destination.%s.missing_policy 必须是 keep 或 delete" % name)
        dest.setdefault("confirm_delete", False)
        _boolean(dest["confirm_delete"], "destination.%s.confirm_delete" % name)
        if dest["missing_policy"] == "delete" and dest["confirm_delete"] is not True:
            raise ConfigError("destination.%s 使用 missing_policy=delete 时必须显式设置 confirm_delete=true" % name)
        if dest["missing_policy"] == "keep" and dest["confirm_delete"] is True:
            raise ConfigError("destination.%s 只有 missing_policy=delete 时才允许 confirm_delete=true" % name)
        _budget_options(dest, "destination." + name)
        maps = dest.get("maps")
        if not isinstance(maps, list) or not maps:
            raise ConfigError("destination.maps 必须是非空数组")
        mapped_sources = set()
        normalized_maps = []
        remote_bases = []
        for map_value in maps:
            mapping = dict(_object(map_value, "map"))
            _keys(mapping, ("source", "remote_base"), "map")
            source_name = _name(mapping.get("source"), "map.source")
            if source_name not in source_names:
                raise ConfigError("map.source 引用了未知 source: {}".format(source_name))
            if source_name in mapped_sources:
                raise ConfigError("同一 destination 中 source 映射重复: {}".format(source_name))
            mapped_sources.add(source_name)
            remote_base = _text(mapping.get("remote_base"), "map.remote_base")
            if not is_safe_remote_base(remote_base):
                raise ConfigError("map.remote_base 必须是以 / 开头且没有 . / .. / 重复分隔符的远端路径")
            remote_base = remote_base.rstrip("/") or "/"
            for previous in remote_bases:
                if remote_base == previous or remote_base.startswith(previous.rstrip("/") + "/") or previous.startswith(remote_base.rstrip("/") + "/"):
                    raise ConfigError("同一 destination 的 remote_base 不能重叠，以免不同 source 相互覆盖")
            for previous_name, previous in remote_targets.get(dest["remote"], []):
                if remote_base == previous or remote_base.startswith(previous.rstrip("/") + "/") or previous.startswith(remote_base.rstrip("/") + "/"):
                    raise ConfigError("目的地 %s 与 %s 在同一 remote 下的 remote_base 重叠，不能作为独立备份目标" % (name, previous_name))
            remote_bases.append(remote_base)
            mapping["remote_base"] = remote_base
            normalized_maps.append(mapping)
        dest["maps"] = normalized_maps
        remote_targets.setdefault(dest["remote"], []).extend((name, m["remote_base"]) for m in normalized_maps)
        destinations.append(dest)
    return destinations



def _validate_path_layout(general, sources):
    """Reject state/credential paths inside backup sources or each other."""
    for source in sources:
        root = os.path.realpath(source["root"])
        for key in ("db", "log_dir", "lock", "rclone_config"):
            candidate = os.path.realpath(general[key])
            if os.path.commonpath((root, candidate)) == root:
                raise ConfigError("general.{} 不能位于备份源 {} 内".format(key, source["name"]))
    file_keys = ["db", "lock", "rclone_config"]
    if os.path.isabs(general["rclone"]):
        file_keys.append("rclone")
    file_paths = [os.path.realpath(general[key]) for key in file_keys]
    db_path = os.path.realpath(general["db"])
    sidecar_paths = [os.path.realpath(db_path + suffix) for suffix in (".guard", "-wal", "-shm")]
    for index, path in enumerate(file_paths):
        for other in file_paths[index + 1:]:
            if os.path.commonpath((path, other)) in (path, other):
                raise ConfigError("db、lock、rclone_config、rclone 必须使用互不重叠的文件路径")
        if os.path.commonpath((path, os.path.realpath(general["log_dir"]))) == path:
            raise ConfigError("log_dir 不能与配置的文件路径重叠")
        if index != 0:
            for sidecar in sidecar_paths:
                if os.path.commonpath((path, sidecar)) in (path, sidecar):
                    raise ConfigError("配置文件路径不能与 manifest 的 .guard / -wal / -shm 文件重叠")
    log_dir = os.path.realpath(general["log_dir"])
    if any(os.path.commonpath((sidecar, log_dir)) == sidecar for sidecar in sidecar_paths):
        raise ConfigError("log_dir 不能与 manifest 的 .guard / -wal / -shm 文件重叠")



def validate_config(config, config_path):
    """Validate in memory; relative paths retain the original config directory."""
    config_path = os.path.abspath(os.path.expanduser(os.fspath(config_path)))
    _object(config, "配置")
    _keys(config, ("general", "sources", "destinations", "rotation", "change_guard", "retry"), "配置")
    base = os.path.dirname(config_path)
    general = _validate_general(config.get("general"), base)
    sources, source_names = _validate_sources(config.get("sources"), base)
    destinations = _validate_destinations(config.get("destinations"), source_names)
    _validate_path_layout(general, sources)
    change_guard = _change_guard(config.get("change_guard", {}))
    for dest in destinations:
        if dest["missing_policy"] == "delete" and not change_guard["enabled"]:
            raise ConfigError("destination.%s 使用 missing_policy=delete 时必须启用 change_guard.enabled，"
                              "以避免异常缺失或挂载错误级联删除远端文件" % dest["name"], "change_guard.enabled")
    return {"general": general, "sources": sources, "destinations": destinations,
            "rotation": _rotation(config.get("rotation", {}), destinations),
            "retry": _retry(config.get("retry", {})),
            "change_guard": change_guard}
