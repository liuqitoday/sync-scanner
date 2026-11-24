#!/bin/sh
# Optional, independent web service; does not start backups or take their lock.
set -eu
umask 077

scanner_project_dir=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd) || exit 4
scanner_python=${SYNC_SCANNER_PYTHON:-/usr/bin/python3}
scanner_config=${SYNC_SCANNER_CONFIG:-$scanner_project_dir/config.json}

if ! command -v "$scanner_python" >/dev/null 2>&1; then
    printf '%s\n' "sync-scanner: Python executable not found: $scanner_python" >&2
    exit 4
fi

PYTHONPATH=$scanner_project_dir/src${PYTHONPATH:+:$PYTHONPATH}
export PYTHONPATH
exec "$scanner_python" -m sync_scanner web -c "$scanner_config" "$@"
