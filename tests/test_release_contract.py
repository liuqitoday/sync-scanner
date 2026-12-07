"""Release archive allowlist and package-data contracts."""

import importlib.util
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


def _release_module():
    path = ROOT / "scripts/build-release.py"
    spec = importlib.util.spec_from_file_location("build_release", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseContractTests(unittest.TestCase):
    def setUp(self):
        self.release = _release_module()
        self.files = self.release.release_files(ROOT)
        self.relative = {path.relative_to(ROOT).as_posix() for path in self.files}

    def test_release_allowlist_contains_required_operational_files(self):
        self.assertTrue(self.release.REQUIRED_RELEASE_FILES <= self.relative)
        self.assertTrue({
            "src/sync_scanner/web_static/index.html",
            "src/sync_scanner/web_static/app.js",
            "src/sync_scanner/web_static/style.css",
            "scripts/reconcile-remote-prefix.py",
            "scripts/migrate-endpoint-fingerprint.py",
            "config.example.json",
            ".gitignore",
        } <= self.relative)

    def test_extracted_release_contracts_run_without_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory)
            built = subprocess.run(
                [sys.executable, str(ROOT / "scripts/build-release.py"), "--output", str(output)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stdout)
            archive = next(output.glob("*.tar.gz"))
            with tarfile.open(archive, "r:gz") as bundle:
                bundle.extractall(output / "unpacked")
            unpacked = next((output / "unpacked").iterdir())
            checked = subprocess.run(
                [sys.executable, "-m", "unittest", "tests.test_repo_contracts", "-q"],
                cwd=unpacked, env=dict(os.environ, PYTHONPATH=str(unpacked / "src")),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertEqual(checked.returncode, 0, checked.stdout)

    def test_release_allowlist_does_not_ship_developer_context(self):
        # Design/architecture records are optional explanatory material. The
        # archive remains usable without them.
        self.assertNotIn("REQUIREMENTS.md", self.relative)
        self.assertNotIn("docs/CONTRACTS.md", self.relative)
        self.assertNotIn("docs/architecture/README.md", self.relative)
        self.assertNotIn("docs/adr/0001-layered-modules.md", self.relative)

    def test_release_allowlist_excludes_private_and_runtime_state(self):
        errors = self.release.validate_release_files(ROOT, self.files)
        self.assertEqual(errors, [])
        for path in self.files:
            relative = path.relative_to(ROOT).as_posix()
            self.assertFalse(relative.startswith("private/"), relative)
            self.assertFalse(relative.startswith("analysis/"), relative)
            self.assertNotIn(relative, {"config.json", "rclone.conf", "state.db"})
            self.assertFalse(relative.endswith((".web-token", ".log", ".db", ".db-wal", ".db-shm")), relative)

    def test_validator_rejects_forbidden_runtime_files(self):
        candidates = self.files + [ROOT / "private" / "deployment-record.md", ROOT / "state.db"]
        errors = self.release.validate_release_files(ROOT, candidates)
        self.assertTrue(any("private/analysis" in error for error in errors))
        self.assertTrue(any("runtime state" in error for error in errors))

    def test_validator_rejects_missing_operational_file(self):
        candidates = [path for path in self.files
                      if path.relative_to(ROOT).as_posix() != "docs/WEB.md"]
        errors = self.release.validate_release_files(ROOT, candidates)
        self.assertIn("missing required operational file: docs/WEB.md", errors)

    def test_package_data_covers_static_assets(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for pattern in ("web_static/*.html", "web_static/*.css", "web_static/*.js"):
            self.assertIn(pattern, pyproject)


if __name__ == "__main__":
    unittest.main()
