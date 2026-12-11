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
        paper = re.search(r"--paper: (#[0-9a-fA-F]{6})", css)[1]
        self.assertIn(f'<meta name="theme-color" content="{paper}">', _read("index.html"))

    def _contrast(self, foreground, background):
        def luminance(value):
            channels = [int(value[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]
            channels = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4 for channel in channels]
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
        high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    def test_design_tokens_meet_contrast_thresholds(self):
        css = _read("style.css")
        tokens = dict(re.findall(r"--([a-z-]+): (#[0-9a-fA-F]{6})", css))
        pairs = (("ink", "surface"), ("muted", "paper"), ("muted", "surface"),
                 ("surface", "accent"), ("surface", "accent-hover"), ("accent", "paper"),
                 ("accent", "accent-soft"), ("muted", "accent-soft"), ("muted", "amber-soft"),
                 ("muted", "red-soft"), ("green", "green-soft"), ("amber", "amber-soft"), ("red", "red-soft"),
                 ("surface", "status-surface"), ("status-muted", "status-surface"))
        for foreground, background in pairs:
            self.assertGreaterEqual(self._contrast(tokens[foreground], tokens[background]), 4.5,
                                    "%s on %s" % (foreground, background))
        for background in ("surface", "paper", "accent-soft"):
            self.assertGreaterEqual(self._contrast(tokens["line-control"], tokens[background]), 3, background)

    def test_javascript_element_ids_exist_in_html(self):
        html = _read("index.html")
        html_ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(html_ids), len(set(html_ids)))
        js = _read("app.js")
        js_ids = set(re.findall(r"\$\('([^']+)'\)", js))
        self.assertEqual(sorted(js_ids - set(html_ids)), [])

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
        block = js.split("const fieldGroups = [", 1)[1].split("\n];", 1)[0]
        ui_keys = []
        for section, fields in re.findall(r'\{section: "(\w+)", title: "[^"]+", fields: \[(.*?)\]\}', block, re.S):
            ui_keys.extend((section, key) for key in re.findall(r'\["([a-z_]+)"\s*,', fields))
        self.assertCountEqual(ui_keys, [(section, key) for section, keys in EDITABLE.items() for key in keys])

    def test_status_fields_used_by_ui_are_produced(self):
        js = _read("app.js")
        self.assertIn("data.refresh_seconds", js)
        self.assertNotIn("report.paused", js)
        self.assertIn("renderEffectiveConfig(config)", js)

    def test_navigation_and_configuration_review_have_separate_landmarks(self):
        html = _read("index.html")
        nav = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', html, re.S)[1]
        tabs = re.findall(r'data-tab="([^"]+)"', nav)
        self.assertEqual(tabs, ["overview", "destinations", "history", "settings"])
        self.assertTrue(set(tabs).isdisjoint(re.findall(r'\bid="([^"]+)"', html)))
        self.assertIn('id="run-page"', html)
        self.assertIn('<dialog id="config-review"', html)
        self.assertNotIn('id="run-dialog"', html)

    def test_effective_labels_match_limit_keys(self):
        js = _read("app.js")
        block = js.split("const effectiveLabels = [", 1)[1].split("];", 1)[0]
        labels = set(re.findall(r'\["([a-z_]+)"', block))
        self.assertEqual(labels, set(DESTINATION_LIMIT_KEYS))

    def test_settings_links_to_policy_editor_and_destination_list_shows_saved_policy(self):
        html, js = _read("index.html"), _read("app.js")
        nav = re.search(r'<nav id="settings-nav"[^>]*>(.*?)</nav>', html, re.S)[1]
        self.assertIn('<a href="#settings/deletion" data-settings-nav="deletion">删除策略</a>', nav)
        self.assertRegex(html, r'data-settings-panel="deletion"[^>]*>[\s\S]*?<ul id="policy-list"')
        self.assertIn('deletionPolicyLink(dest, config.readonly)', js)
        page = js.split('function renderDestinationPage()', 1)[1].split('\n}', 1)[0]
        self.assertNotIn('deletionPolicyLink(', page)
        self.assertIn('policyNames[dest.missing_policy]', page)
        self.assertIn('routeLink(dest.name, destinationHref(dest.name)', page)

    def test_policy_shortcuts_navigate_to_the_guarded_destination_editor(self):
        js = _read("app.js")
        link = js.split('function deletionPolicyLink(', 1)[1].split('\n}', 1)[0]
        self.assertIn('`${destinationHref(destination.name)}?panel=deletion-policy`', link)
        page = js.split('function renderDestinationPage()', 1)[1].split('\n}', 1)[0]
        self.assertRegex(page, r'if \(selected\) \{\s*card\.append\(deletionPolicySection\(')
        self.assertIn('if (selected && state.route.openPolicy)', page)
        opener = js.split('function openDeletionPolicy(', 1)[1].split('\n}', 1)[0]
        self.assertIn('!viewingDestination(destination)', opener)
        self.assertEqual(js.count('deletionPolicySection('), 2)
        self.assertNotIn('requestConfig(', opener)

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
