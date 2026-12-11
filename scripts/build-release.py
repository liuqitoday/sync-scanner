#!/usr/bin/env python3
"""Build a source-only NAS deployment archive from a strict file allowlist."""

import argparse
import hashlib
import io
from pathlib import Path
import re
import tarfile


# Operational documentation is part of the shipped interface.  Keep this set
# small and explicit so deleting an explanatory design document cannot silently
# make the deployment archive unusable.
REQUIRED_RELEASE_FILES = frozenset({
    "README.md",
    "SECURITY.md",
    "docs/DEPLOYMENT.md",
    "docs/OPERATIONS.md",
    "docs/WEB.md",
})

# These paths may exist in a developer workspace but are never deployment input.
FORBIDDEN_RELEASE_PREFIXES = ("private/", "analysis/")
FORBIDDEN_RELEASE_PATHS = frozenset({"config.json", "rclone.conf", "state.db"})
FORBIDDEN_RELEASE_SUFFIXES = (".web-token", ".log", ".db", ".db-wal", ".db-shm")


def release_files(root):
    """Return the explicit source/documentation allowlist shipped to users."""
    root = Path(root)
    # Keep the archive independent from developer history and design prose.
    # Operational guides are the user-facing interface; source and tests carry
    # the executable contract.
    docs = [root / p for p in (
        "docs/DEPLOYMENT.md", "docs/OPERATIONS.md", "docs/WEB.md", "docs/VALIDATION.md",
        "docs/images/overview.png", "docs/images/destinations.png", "docs/images/deletion-policy.png",
    )]
    return sorted(list((root / "src").rglob("*.py")) + list((root / "tests").glob("*.py"))
                  + [root / "src/sync_scanner/web_static" / name for name in ("index.html", "style.css", "app.js")]
                  + docs
                  + [root / p for p in ("README.md", "SECURITY.md", "CHANGELOG.md", "LICENSE",
                                        "pyproject.toml", "config.example.json",
                                        "scripts/run-daily.sh", "scripts/run-web.sh", "scripts/build-release.py",
                                        "scripts/migrate-endpoint-fingerprint.py",
                                        "scripts/reconcile-remote-prefix.py")])


def validate_release_files(root, files):
    """Return policy violations for a candidate release file list.

    Keeping validation separate from archive I/O makes the allowlist executable
    in tests and lets mutation tests prove that each safety rule is active.
    """
    root = Path(root)
    errors = []
    relative = set()
    for path in files:
        path = Path(path)
        try:
            name = path.relative_to(root).as_posix()
        except ValueError:
            errors.append("outside repository: %s" % path)
            continue
        if name in relative:
            errors.append("duplicate release path: %s" % name)
        relative.add(name)
        if path.is_symlink() or not path.is_file():
            errors.append("expected ordinary release file: %s" % name)
        if name in FORBIDDEN_RELEASE_PATHS:
            errors.append("forbidden runtime state: %s" % name)
        if name.startswith(FORBIDDEN_RELEASE_PREFIXES):
            errors.append("forbidden private/analysis path: %s" % name)
        if name.endswith(FORBIDDEN_RELEASE_SUFFIXES):
            errors.append("forbidden runtime artifact: %s" % name)
    for name in sorted(REQUIRED_RELEASE_FILES - relative):
        errors.append("missing required operational file: %s" % name)
    return errors


def main():
    root = Path(__file__).resolve().parents[1]
    version = re.search(r'__version__ = "([0-9.]+)"', (root / "src/sync_scanner/__init__.py").read_text())[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=root / "dist")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    name = "sync-scanner-" + version
    archive = args.output / (name + ".tar.gz")
    files = release_files(root)
    errors = validate_release_files(root, files)
    if errors:
        raise RuntimeError("Invalid release file list:\n" + "\n".join(errors))
    checksums = []
    # Exclusive creation prevents accidentally replacing a release already used.
    with archive.open("xb") as stream:
        with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
            for path in files:
                relative = path.relative_to(root).as_posix()
                content = path.read_bytes()
                checksums.append(hashlib.sha256(content).hexdigest() + "  " + relative)
                item = tarfile.TarInfo(name + "/" + relative)
                item.size, item.mtime = len(content), int(path.stat().st_mtime)
                item.mode = 0o755 if relative.startswith("scripts/") else 0o644
                bundle.addfile(item, io.BytesIO(content))
            manifest = ("\n".join(checksums) + "\n").encode("utf-8")
            item = tarfile.TarInfo(name + "/SHA256SUMS")
            item.size, item.mode = len(manifest), 0o644
            bundle.addfile(item, io.BytesIO(manifest))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = archive.with_name(archive.name + ".sha256")
    checksum.write_text(digest + "  " + archive.name + "\n", encoding="utf-8")
    print(archive)
    print(checksum)
    print("%d source/documentation files; no live config, credentials, databases or logs" % len(files))


if __name__ == "__main__":
    main()
