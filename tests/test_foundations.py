"""Contract tests for leaf architecture primitives (no I/O except temp configs)."""

import unittest

from sync_scanner.config import DEFAULT_GENERAL
from sync_scanner.limits import effective_limits, overridden_limits
from sync_scanner.paths import is_safe_relative_path, is_safe_remote_base
from sync_scanner.web_data import effective_config


class PathRuleTests(unittest.TestCase):
    def test_relative_path_rule_is_shared_and_strict(self):
        for value in ("a", "a/b", "照片/a b.jpg", "a\\b", ".hidden"):
            self.assertTrue(is_safe_relative_path(value), value)
        for value in ("", "/a", "a//b", "a/./b", "a/../b", "a\nb", "a\rb", "a\x00b", None, b"a"):
            self.assertFalse(is_safe_relative_path(value), repr(value))

    def test_remote_base_rule(self):
        for value in ("/", "/backup", "/115_open/disk/Synology/DSM"):
            self.assertTrue(is_safe_remote_base(value), value)
        for value in ("", "backup", "/a//b", "/a/./b", "/a/../b", "/a\\b", "/a:b", "/a\nb", None):
            self.assertFalse(is_safe_remote_base(value), repr(value))


class EffectiveLimitTests(unittest.TestCase):
    def config(self):
        return {
            "general": dict(DEFAULT_GENERAL, bwlimit="20M", max_transfer="2G", timeout="30m"),
            "destinations": [
                {"name": "inherits", "remote": "r", "maps": []},
                {"name": "overrides", "remote": "r", "maps": [], "bwlimit": "5M", "contimeout": "10s"},
            ],
        }

    def test_effective_limits_are_the_single_precedence_rule(self):
        config = self.config()
        inherited = config["destinations"][0]
        overridden = config["destinations"][1]
        self.assertEqual(effective_limits(config["general"], inherited)["bwlimit"], "20M")
        self.assertEqual(effective_limits(config["general"], inherited)["timeout"], "30m")
        self.assertEqual(effective_limits(config["general"], overridden)["bwlimit"], "5M")
        self.assertEqual(effective_limits(config["general"], overridden)["timeout"], "30m")
        self.assertEqual(effective_limits(config["general"], overridden)["contimeout"], "10s")
        self.assertEqual(overridden_limits(inherited), [])
        self.assertEqual(overridden_limits(overridden), ["bwlimit", "contimeout"])

    def test_dashboard_effective_view_uses_the_same_rule(self):
        view = effective_config(self.config())
        by_name = {item["name"]: item for item in view["destinations"]}
        self.assertEqual(view["general"]["bwlimit"], "20M")
        self.assertEqual(by_name["inherits"]["bwlimit"], "20M")
        self.assertEqual(by_name["overrides"]["bwlimit"], "5M")
        self.assertEqual(by_name["overrides"]["timeout"], "30m")
        self.assertEqual(by_name["overrides"]["overrides"], ["bwlimit", "contimeout"])


if __name__ == "__main__":
    unittest.main()
