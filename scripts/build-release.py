#!/usr/bin/env python3
"""Build a source-only NAS deployment archive from a strict file allowlist."""

import argparse
import hashlib
import io
from pathlib import Path
import re
import tarfile


def release_files(root):
    """Return the explicit source/documentation allowlist shipped to users."""
    root = Path(root)
    docs = list((root / "docs").glob("*.md"))
    docs += list((root / "docs/architecture").glob("*.md"))
    docs += list((root / "docs/adr").glob("*.md"))
    return sorted(list((root / "src").rglob("*.py")) + list((root / "tests").glob("*.py"))
                  + [root / "src/sync_scanner/web_static" / name for name in ("index.html", "style.css", "app.js")]
                  + docs
                  + [root / p for p in ("README.md", "REQUIREMENTS.md", "CHANGELOG.md", "LICENSE",
                                        "pyproject.toml", "config.example.json",
                                        "scripts/run-daily.sh", "scripts/run-web.sh", "scripts/build-release.py",
                                        "scripts/migrate-endpoint-fingerprint.py",
                                        "scripts/reconcile-remote-prefix.py")])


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
    checksums = []
    # Exclusive creation prevents accidentally replacing a release already used.
    with archive.open("xb") as stream:
        with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
            for path in files:
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError("Expected ordinary release file: %s" % path)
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
