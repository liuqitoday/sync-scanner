"""Domain identity for rclone remotes and source-to-destination mappings.

A mapping approval and a successful upload are valid only while the complete
source selection, remote path, and endpoint identity remain unchanged. This
module owns both rclone.conf parsing and the fingerprint algorithm; storage
and retry modules consume the resulting values.
"""

import configparser
import hashlib
import json
import os

from .errors import ConfigError


ENDPOINT_FIELDS = ("type", "url", "vendor", "root_folder_id")
IDENTITY_KEYS = ENDPOINT_FIELDS + ("user",)


def parse_remotes(text):
    """Parse rclone.conf text into non-secret endpoint identity fields."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except (configparser.Error, UnicodeError) as exc:
        raise ConfigError("无法解析 rclone 配置的 remote 定义") from exc
    return {remote: {key: parser[remote].get(key) for key in IDENTITY_KEYS}
            for remote in parser.sections()}


def read_remotes(path):
    """Read non-secret remote identity fields from a config file."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return parse_remotes(stream.read())
    except (OSError, UnicodeError) as exc:
        raise ConfigError("无法读取 rclone 配置的 remote 定义") from exc


def fingerprint(config, source, destination, mapping, legacy=False, endpoints=None):
    """Bind approvals to paths, selection rules, and the configured endpoint.

    ``legacy`` reproduces the 0.4.0 identity for explicit ledger migration;
    supplying endpoint definitions avoids rereading a checked config file.
    """
    endpoint = {}
    conf = config["general"]["rclone_config"]
    definitions = read_remotes(conf) if endpoints is None else endpoints
    section = definitions.get(destination["remote"])
    if section is not None:
        endpoint = {key: section.get(key) for key in ENDPOINT_FIELDS}
        # A password rotation keeps the account identity. The old algorithm
        # cannot establish which account supplied the existing copy evidence.
        if not legacy and section.get("user"):
            endpoint["user"] = section.get("user")
    identity = {"root": source["root"], "include": source.get("include", []),
                "exclude": source.get("exclude", []), "remote": destination["remote"],
                "remote_base": mapping["remote_base"], "rclone_config": conf, "endpoint": endpoint}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()


def destination_identity(signatures):
    """Hash the ordered set of mapping fingerprints for one destination."""
    return hashlib.sha256(json.dumps(sorted(signatures)).encode("utf-8")).hexdigest()


def destination_identity_for_config(config, destination):
    """Compute the destination retry identity from configured source mappings."""
    sources = {source["name"]: source for source in config["sources"]}
    signatures = [fingerprint(config, sources[mapping["source"]], destination, mapping)
                  for mapping in destination["maps"]]
    return destination_identity(signatures)
