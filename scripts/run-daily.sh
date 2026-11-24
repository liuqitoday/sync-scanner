#!/bin/sh
# The Python CLI owns the manifest lock and logging. Do not add an outer flock.
set -eu
umask 077

scanner_project_dir=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd) || exit 4
scanner_python=${SYNC_SCANNER_PYTHON:-/usr/bin/python3}
scanner_config=${SYNC_SCANNER_CONFIG:-$scanner_project_dir/config.json}
scanner_command=run

if ! command -v "$scanner_python" >/dev/null 2>&1; then
    printf '%s\n' "sync-scanner: Python executable not found: $scanner_python" >&2
    exit 4
fi

# A POSIX for loop expands its argument list once. Shift each original argument
# and append only the arguments that should reach argparse, preserving quoting.
for scanner_argument do
    shift
    case "$scanner_argument" in
        --plan|--dry-run) scanner_command=plan ;;
        *) set -- "$@" "$scanner_argument" ;;
    esac
done

PYTHONPATH=$scanner_project_dir/src${PYTHONPATH:+:$PYTHONPATH}
export PYTHONPATH

# exec preserves the CLI's exit code and lets it receive termination signals.
# A later user-supplied -c/--config overrides the default config argument.
exec "$scanner_python" -m sync_scanner "$scanner_command" -c "$scanner_config" "$@"
