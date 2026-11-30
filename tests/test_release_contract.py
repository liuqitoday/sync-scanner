"""Release archive allowlist and package-data contracts."""

import importlib.util
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


def _release_module():
    path = ROOT / "scripts/build-release.py"
    spec = importlib.util.spec_from_file_location("build_release", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseContractTests(unittest.TestCase):
    def test_release_allowlist_contains_required_user_files(self):
        relative = {path.relative_to(ROOT).as_posix() for path in _release_module().release_files(ROOT)}
        required = {
            "src/sync_scanner/web_static/index.html",
            "src/sync_scanner/web_static/app.js",
            "src/sync_scanner/web_static/style.css",
            "scripts/reconcile-remote-prefix.py",
            "scripts/migrate-endpoint-fingerprint.py",
            "docs/architecture/README.md",
            "docs/adr/0001-layered-modules.md",
            "config.example.json",
        }
        self.assertEqual(sorted(required - relative), [])

    def test_release_allowlist_excludes_private_and_runtime_state(self):
        paths = _release_module().release_files(ROOT)
        for path in paths:
            relative = path.relative_to(ROOT).as_posix()
            self.assertFalse(relative.startswith("private/"), relative)
            self.assertFalse(relative.startswith("analysis/"), relative)
            self.assertNotIn(relative, {"config.json", "rclone.conf", "state.db"})
            self.assertFalse(relative.endswith((".web-token", ".log", ".db", ".db-wal", ".db-shm")), relative)

    def test_package_data_covers_static_assets(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for pattern in ("web_static/*.html", "web_static/*.css", "web_static/*.js"):
            self.assertIn(pattern, pyproject)


if __name__ == "__main__":
    unittest.main()
