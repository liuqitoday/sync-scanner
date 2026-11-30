"""Static UI, API and release-facing contract checks (stdlib only)."""

import json
import pathlib
import re
import unittest

from sync_scanner.config import load_config
from sync_scanner.limits import DESTINATION_LIMIT_KEYS
from sync_scanner.web import ASSETS
from sync_scanner.web_data import EDITABLE


ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/sync_scanner/web_static"


def _read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class WebContractTests(unittest.TestCase):
    def test_design_system_has_one_token_layer(self):
        css = _read("style.css")
        self.assertEqual(css.count(":root {"), 1)
        self.assertRegex(css, r"\.nav \{[^}]*position: relative")
        self.assertIn("--paper: #f2f0ea", css)
        self.assertIn('content="#f2f0ea"', _read("index.html"))

    def test_javascript_element_ids_exist_in_html(self):
        html = _read("index.html")
        html_ids = set(re.findall(r'\bid="([^"]+)"', html))
        js = _read("app.js")
        js_ids = set(re.findall(r"\$\('([^']+)'\)", js))
        self.assertEqual(sorted(js_ids - html_ids), [])

    def test_static_assets_are_registered_and_local(self):
        self.assertEqual(set(ASSETS), {"/", "/app.js", "/style.css"})
        html = _read("index.html")
        for attribute in re.findall(r'(?:href|src)="([^"]+)"', html):
            self.assertTrue(attribute.startswith("/") or attribute.startswith("#"), attribute)
            self.assertNotIn("://", attribute)
        self.assertNotRegex(html, r"\bstyle\s*=")
        self.assertNotRegex(html, r"<script(?![^>]*src=)")

    def test_settings_ui_fields_match_backend_editable_keys(self):
        js = _read("app.js")
        block = js.split("const fields = {", 1)[1].split("\n};", 1)[0]
        ui_keys = set(re.findall(r'\["([a-z_]+)"\s*,', block))
        backend_keys = {key for keys in EDITABLE.values() for key in keys}
        self.assertEqual(ui_keys, backend_keys)

    def test_status_fields_used_by_ui_are_produced(self):
        js = _read("app.js")
        self.assertIn("data.refresh_seconds", js)
        self.assertNotIn("report.paused", js)
        self.assertIn("renderEffectiveConfig(state.config)", js)

    def test_effective_labels_match_limit_keys(self):
        js = _read("app.js")
        block = js.split("const effectiveLabels = [", 1)[1].split("];", 1)[0]
        labels = set(re.findall(r'\["([a-z_]+)"', block))
        self.assertEqual(labels, set(DESTINATION_LIMIT_KEYS))

    def test_example_config_is_valid(self):
        config = load_config(ROOT / "config.example.json")
        self.assertTrue(config["sources"])
        self.assertTrue(config["destinations"])

    def test_version_metadata_is_consistent(self):
        version = re.search(r'__version__ = "([0-9.]+)"', (ROOT / "src/sync_scanner/__init__.py").read_text())[1]
        pyproject = re.search(r'^version = "([0-9.]+)"', (ROOT / "pyproject.toml").read_text(), re.M)[1]
        self.assertEqual(version, pyproject)
        self.assertIn("当前版本 " + version, (ROOT / "docs/WEB.md").read_text())


if __name__ == "__main__":
    unittest.main()
