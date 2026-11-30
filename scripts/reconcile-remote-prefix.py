#!/usr/bin/env python3
"""Mark files that already exist on one remote prefix as uploaded.

Use this when a destination has content that Cloud Sync never recorded (for
example a task that was recreated): ``adopt --mode cloud-sync`` marks the whole
subtree pending, and a normal run would upload it again.  This tool compares a
one-time remote listing with the local manifest and marks same-path, same-size
files as ``ok``.  It never uploads and never touches rows outside the prefix.

Generate the listing with rclone first, for example:

    rclone --config rclone.conf lsf -R --files-only --format ps --separator '|' \
      "openlist:/115_open/disk/Synology/DSM/alice" > /tmp/alice.txt

Then:

    python3 scripts/reconcile-remote-prefix.py -c config.json \
      --dest 115 --source homes --prefix alice --listing /tmp/alice.txt
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from sync_scanner.config import load_config
from sync_scanner.db import Manifest
from sync_scanner.identity import fingerprint


def parse_args():
    parser = argparse.ArgumentParser(description="按远端前缀回填已上传状态，不上传")
    parser.add_argument("-c", "--config", required=True)
    parser.add_argument("--dest", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--prefix", required=True, help="相对于 source 根的远端前缀，例如 alice")
    parser.add_argument("--listing", required=True,
                        help="rclone lsf -R --files-only --format ps --separator '|' 的输出")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    prefix = args.prefix.strip("/")
    if not prefix or ".." in prefix.split("/"):
        raise SystemExit("prefix 无效")

    config = load_config(args.config)
    source = next((s for s in config["sources"] if s["name"] == args.source), None)
    dest = next((d for d in config["destinations"] if d["name"] == args.dest), None)
    if source is None or dest is None:
        raise SystemExit("未知 source 或 destination")
    mapping = next((m for m in dest["maps"] if m["source"] == source["name"]), None)
    if mapping is None:
        raise SystemExit("destination 没有该 source 的映射")
    signature = fingerprint(config, source, dest, mapping)

    entries = {}
    with open(args.listing, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            line = line.rstrip("\n")
            if not line or "|" not in line:
                continue
            path, size = line.rsplit("|", 1)
            try:
                size = int(size)
            except ValueError:
                continue
            if not path:
                continue
            entries[prefix + "/" + path] = size

    db = Manifest(config["general"]["db"])
    try:
        source_id, dest_id = db.ids(source["name"], dest["name"])
        matched = size_diff = not_local = 0
        matched_bytes = 0
        window_start = prefix + "/"
        with db.conn:
            for rel_path, remote_size in entries.items():
                if not rel_path.startswith(window_start):
                    continue
                row = db.conn.execute(
                    """SELECT id,size,mtime_ns FROM file
                       WHERE source_id=? AND rel_path=? AND present=1""",
                    (source_id, rel_path)).fetchone()
                if row is None:
                    not_local += 1
                    continue
                if row["size"] != remote_size:
                    size_diff += 1
                    continue
                if not args.dry_run:
                    db.mark_ok(row["id"], dest_id, signature, row["size"], row["mtime_ns"])
                matched += 1
                matched_bytes += row["size"]
        print("listing=%d matched=%d not_local=%d size_diff=%d bytes=%d%s" % (
            len(entries), matched, not_local, size_diff, matched_bytes,
            " (dry-run)" if args.dry_run else ""))
        if size_diff:
            print("size_diff 的文件未标记，仍会重新上传", file=sys.stderr)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
