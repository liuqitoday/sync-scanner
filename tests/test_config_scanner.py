import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sync_scanner.config import DEFAULT_EXCLUDES, load_config, parse_duration, parse_size
from sync_scanner.errors import ConfigError, ScannerError
from sync_scanner.scanner import FileInfo, ScanStats, safe_open, safe_stat, scan_source


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "config.json"
        self.config = {
            "general": {
                "db": "state/state.db", "log_dir": "state/logs", "lock": "state/lock",
                "rclone": "rclone", "rclone_config": "state/rclone.conf",
            },
            "sources": [{"name": "照片", "root": "source"}],
            "destinations": [{"name": "115", "remote": "openlist", "maps": [
                {"source": "照片", "remote_base": "/Backup/照片"}
            ]}],
        }

    def load(self, config=None):
        self.path.write_text(json.dumps(self.config if config is None else config), encoding="utf-8")
        return load_config(self.path)

    def test_defaults_relative_paths_and_no_side_effects(self):
        result = self.load()
        self.assertEqual(result["general"]["db"], str(self.root / "state/state.db"))
        self.assertEqual(result["general"]["max_transfer"], "20G")
        self.assertEqual(result["general"]["retries"], 1)
        self.assertEqual(result["general"]["rclone"], "rclone")
        self.assertEqual(result["general"]["upload_order"], "path")
        self.assertEqual(result["general"]["blacklist"], [])
        self.assertEqual(result["sources"][0]["exclude"], list(DEFAULT_EXCLUDES))
        self.assertEqual(result["destinations"][0]["missing_policy"], "keep")
        self.assertFalse(result["destinations"][0]["confirm_delete"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json"])

    def test_deep_json_is_reported_as_a_configuration_error(self):
        self.path.write_text("[" * 2000 + "0" + "]" * 2000, encoding="utf-8")
        with self.assertRaises(ConfigError) as error:
            load_config(self.path)
        self.assertEqual(error.exception.code, 2)

    def test_sizes_and_durations(self):
        for value, expected in [(0, 0), (10, 10), ("12B", 12), ("1.5G", 1610612736), ("2MiB", 2097152), ("20G", 21474836480), ("512", 512)]:
            with self.subTest(value=value):
                self.assertEqual(parse_size(value), expected)
        for value, expected in [(2.5, 2.5), ("0", 0), ("4h", 14400), ("1h30m", 5400), ("20ms", .02), ("2d", 172800)]:
            with self.subTest(value=value):
                self.assertEqual(parse_duration(value), expected)
        for value in (True, -1, "nan", "1.1B", "1G --delete", "-1", None, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    parse_size(value)
        for value in (True, -1, float("nan"), float("inf"), "1h blah", "", None):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    parse_duration(value)

    def test_duplicate_and_non_finite_json_values_are_rejected(self):
        self.path.write_text('{"general": {}, "general": {}}', encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.path)
        self.path.write_text('{"general": {"tpslimit": NaN}}', encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_invalid_json_and_missing_config_are_configuration_errors(self):
        with self.assertRaises(ConfigError):
            load_config(self.path)
        self.path.write_text("{ invalid }", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_bad_option_values_are_rejected(self):
        for key, value in [
            ("max_tranfer", "1G"), ("transfers", 2), ("transfers", True),
            ("checkers", 0), ("tpslimit", 0), ("tpslimit", float("nan")),
            ("missing_policy", "delete"), ("hash_on_mtime_change", True),
            ("max_duration", "0s"), ("max_transfer", "0"), ("bwlimit", "off"),
            ("max_transfer", None), ("tpslimit", 10 ** 400),
            ("upload_order", "random"), ("upload_order", None),
            ("retries", 3),
            ("batch_size", -1), ("db", "../elsewhere.db"), ("rclone", "--help"),
        ]:
            config = copy.deepcopy(self.config)
            config["general"][key] = value
            with self.subTest(key=key, value=value):
                with self.assertRaises(ConfigError):
                    self.load(config)

    def test_state_and_credentials_cannot_be_under_source(self):
        for key in ("db", "log_dir", "lock", "rclone_config"):
            config = copy.deepcopy(self.config)
            config["general"][key] = "source/inside"
            with self.subTest(key=key):
                with self.assertRaises(ConfigError):
                    self.load(config)

    def test_state_alias_under_source_is_rejected(self):
        (self.root / "source").mkdir()
        (self.root / "alias").symlink_to(self.root / "source", target_is_directory=True)
        self.config["general"]["log_dir"] = "alias/logs"
        with self.assertRaises(ConfigError):
            self.load()

    def test_name_mapping_and_path_errors(self):
        mutations = [
            lambda c: c["sources"].append(dict(c["sources"][0])),
            lambda c: c["destinations"].append(copy.deepcopy(c["destinations"][0])),
            lambda c: c["destinations"][0]["maps"].append(dict(c["destinations"][0]["maps"][0])),
            lambda c: c["destinations"][0]["maps"][0].update(source="unknown"),
            lambda c: c["destinations"][0].update(remote="remote:/path"),
            lambda c: c["destinations"][0]["maps"][0].update(remote_base="/Backup/../oops"),
            lambda c: c["destinations"][0]["maps"][0].update(remote_base="relative/path"),
            lambda c: c["destinations"][0]["maps"][0].update(remote_base="/dav//oops"),
            lambda c: c["sources"][0].update(root=""),
            lambda c: c["sources"][0].update(exclude="*.tmp"),
            lambda c: c["sources"][0].update(include=["bad\nname"]),
        ]
        for index, mutation in enumerate(mutations):
            config = copy.deepcopy(self.config)
            mutation(config)
            with self.subTest(index=index):
                with self.assertRaises(ConfigError):
                    self.load(config)

    def test_overlapping_remote_roots_are_rejected(self):
        self.config["sources"].append({"name": "second", "root": "source2"})
        self.config["destinations"][0]["maps"].append({"source": "second", "remote_base": "/Backup/照片/sub"})
        with self.assertRaises(ConfigError):
            self.load()

    def test_shared_remote_allows_distinct_roots_and_rejects_overlapping_destinations(self):
        self.config["destinations"].append({"name": "aliyun", "remote": "openlist", "maps": [
            {"source": "照片", "remote_base": "/Backup/照片2"}]})
        self.assertEqual(len(self.load()["destinations"]), 2)
        for path in ("/Backup/照片", "/Backup/照片/child", "/Backup", "/"):
            self.config["destinations"][1]["maps"][0]["remote_base"] = path
            with self.subTest(path=path), self.assertRaises(ConfigError):
                self.load()

    def test_duplicate_or_nested_local_roots_are_rejected(self):
        for root in ("source", "source/subdirectory"):
            config = copy.deepcopy(self.config)
            config["sources"].append({"name": "duplicate", "root": root})
            with self.subTest(root=root):
                with self.assertRaises(ConfigError):
                    self.load(config)

    def test_state_file_aliases_and_directory_collisions_are_rejected(self):
        (self.root / "state").mkdir()
        (self.root / "state/state.db").touch()
        (self.root / "state/alias").symlink_to(self.root / "state/state.db")
        for key, value in (("lock", "state/alias"), ("log_dir", "state/state.db"), ("lock", "state/state.db/lock")):
            config = copy.deepcopy(self.config)
            config["general"][key] = value
            with self.subTest(key=key, value=value):
                with self.assertRaises(ConfigError):
                    self.load(config)

    def test_database_sidecars_cannot_be_used_for_other_state_files(self):
        for suffix in (".guard", "-wal", "-shm"):
            for key in ("lock", "rclone_config", "log_dir", "rclone"):
                config = copy.deepcopy(self.config)
                config["general"][key] = "state/state.db" + suffix
                with self.subTest(suffix=suffix, key=key):
                    with self.assertRaises(ConfigError):
                        self.load(config)
        (self.root / "state").mkdir()
        (self.root / "sidecar-alias").symlink_to(self.root / "state/state.db.guard")
        self.config["general"]["lock"] = "sidecar-alias"
        with self.assertRaises(ConfigError):
            self.load()

    def test_destination_limits_and_user_excludes(self):
        self.config["destinations"][0].update(bwlimit=1024, max_transfer="1G", max_duration="10m",
                                             timeout="10m", contimeout="45s")
        self.config["sources"][0]["exclude"] = [".git", "*.tmp", "@eaDir"]
        result = self.load()
        self.assertEqual(result["destinations"][0]["bwlimit"], "1024B")
        self.assertEqual(result["destinations"][0]["timeout"], "10m")
        self.assertEqual(result["destinations"][0]["contimeout"], "45s")
        self.assertEqual(result["sources"][0]["exclude"].count("@eaDir"), 1)
        self.assertIn("*.tmp", result["sources"][0]["exclude"])

    def test_blacklist_accepts_only_exact_relative_paths(self):
        self.config["general"]["blacklist"] = ["a/b.mov", "a/b.mov", "照片/有 空格.jpg"]
        result = self.load()
        self.assertEqual(result["general"]["blacklist"], ["a/b.mov", "照片/有 空格.jpg"])
        for value in ("a", ["../a"], ["/a"], ["a/"], ["a//b"], ["a\\b"]):
            config = copy.deepcopy(self.config)
            config["general"]["blacklist"] = value
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self.load(config)

    def test_destination_delete_policy_needs_confirmation_and_guard(self):
        destination = self.config["destinations"][0]
        destination["missing_policy"] = "delete"
        with self.assertRaises(ConfigError):
            self.load()
        destination["confirm_delete"] = True
        with self.assertRaises(ConfigError):
            self.load()
        self.config["change_guard"] = {"enabled": True}
        result = self.load()
        self.assertEqual(result["destinations"][0]["missing_policy"], "delete")
        self.assertTrue(result["destinations"][0]["confirm_delete"])

    def test_destination_missing_policy_rejects_ambiguous_values(self):
        for destination_update in (
                {"missing_policy": "archive"},
                {"missing_policy": None},
                {"missing_policy": "keep", "confirm_delete": True},
                {"missing_policy": "delete", "confirm_delete": "yes"},
                {"missing_policy": "delete", "confirm_delete": False},
        ):
            config = copy.deepcopy(self.config)
            config["destinations"][0].update(destination_update)
            config["change_guard"] = {"enabled": True}
            with self.subTest(update=destination_update), self.assertRaises(ConfigError):
                self.load(config)

    def test_global_delete_policy_is_still_rejected(self):
        self.config["general"]["missing_policy"] = "delete"
        with self.assertRaises(ConfigError):
            self.load()

    def test_destination_timeout_must_be_positive(self):
        for key in ("timeout", "contimeout"):
            self.config["destinations"][0][key] = "0s"
            with self.subTest(key=key), self.assertRaises(ConfigError):
                self.load()
            del self.config["destinations"][0][key]


class ScannerTests(unittest.TestCase):
    def test_unsupported_runtime_fails_clearly_before_scanning(self):
        with mock.patch.object(os, "supports_dir_fd", set()):
            with self.assertRaisesRegex(ScannerError, "安全扫描接口"):
                list(scan_source(self.source, ScanStats()))
            with self.assertRaisesRegex(ScannerError, "安全扫描接口"):
                safe_stat(self.source_root, "file.txt")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source_root = self.root / "source"
        self.source_root.mkdir()
        self.source = {"name": "test", "root": str(self.source_root)}

    def create(self, relative, data=b"example"):
        path = self.source_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def scan(self):
        stats = ScanStats()
        records = list(scan_source(self.source, stats))
        return {record.rel_path: record for record in records}, stats

    def test_scans_metadata_unicode_and_empty_files_without_reading_content(self):
        path = self.create('照片/有空格 "name".jpg')
        empty = self.create("empty", b"")
        self.create(".git/data")
        with mock.patch("builtins.open", side_effect=AssertionError("must not read content")):
            records, stats = self.scan()
        self.assertEqual(set(records), {'照片/有空格 "name".jpg', "empty", ".git/data"})
        self.assertEqual(records['照片/有空格 "name".jpg'].mtime_ns, path.stat().st_mtime_ns)
        self.assertEqual(records["empty"].size, empty.stat().st_size)
        self.assertEqual(stats.files, 3)
        self.assertEqual(stats.errors, 0)

    def test_prunes_defaults_and_configured_directory_globs(self):
        for excluded in DEFAULT_EXCLUDES:
            self.create(excluded + "/many/nested/file")
        self.create("cache/deep/file")
        self.create("keep/file")
        self.create("keep/scratch.tmp")
        self.source["exclude"] = ["cache/**", "*.tmp"]
        records, stats = self.scan()
        self.assertEqual(set(records), {"keep/file"})
        self.assertEqual(stats.directories, 2)
        self.assertEqual(stats.skipped, len(DEFAULT_EXCLUDES) + 2)

    def test_include_globstar_does_not_prune_parent_directories(self):
        self.create("root.jpg")
        self.create("deep/tree/nested.jpg")
        self.create("deep/tree/nested.raw")
        self.source["include"] = ["**/*.jpg"]
        records, stats = self.scan()
        self.assertEqual(set(records), {"root.jpg", "deep/tree/nested.jpg"})
        self.assertEqual(stats.directories, 3)

    def test_directory_include_selects_descendants(self):
        self.create("photos/deep/a.raw")
        self.create("other/b.raw")
        self.source["include"] = ["photos/"]
        records, _ = self.scan()
        self.assertEqual(set(records), {"photos/deep/a.raw"})

    def test_symlinks_are_skipped_and_never_followed(self):
        self.create("real/file")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_text("secret", encoding="utf-8")
        (self.source_root / "external").symlink_to(outside, target_is_directory=True)
        (self.source_root / "cycle").symlink_to(self.source_root, target_is_directory=True)
        (self.source_root / "filelink").symlink_to(self.source_root / "real/file")
        records, stats = self.scan()
        self.assertEqual(set(records), {"real/file"})
        self.assertEqual(stats.skipped, 3)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(set(stats.unsafe_prefixes), {"external", "cycle", "filelink"})

    def test_root_symlink_or_missing_source_is_fatal(self):
        alias = self.root / "alias"
        alias.symlink_to(self.source_root, target_is_directory=True)
        for root in (alias, self.root / "missing"):
            with self.subTest(root=root):
                with self.assertRaises(ScannerError):
                    list(scan_source({"root": str(root)}, ScanStats()))

    def test_unsupported_names_do_not_abort_other_files(self):
        self.create("normal")
        self.create("bad\nname")
        self.create("bad\rname")
        records, stats = self.scan()
        self.assertEqual(set(records), {"normal"})
        self.assertEqual(stats.errors, 2)
        self.assertIn("", stats.unsafe_prefixes)
        self.assertTrue(all("\n" not in warning for warning in stats.warnings))

    def test_inaccessible_subtree_retains_safe_prefix_and_scans_siblings(self):
        self.create("blocked/file")
        self.create("okay/file")
        from sync_scanner import scanner
        original = scanner._open_relative_directory

        def denied(root_fd, relative):
            if relative == "blocked":
                raise PermissionError("injected permission failure")
            return original(root_fd, relative)

        with mock.patch.object(scanner, "_open_relative_directory", side_effect=denied):
            records, stats = self.scan()
        self.assertEqual(set(records), {"okay/file"})
        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.unsafe_prefixes, ["blocked"])

    def test_safe_stat_rejects_traversal_and_links_in_every_parent(self):
        file = self.create("real/file", b"abc")
        (self.source_root / "alias").symlink_to(self.source_root / "real", target_is_directory=True)
        (self.source_root / "linkedfile").symlink_to(file)
        result = safe_stat(str(self.source_root), "real/file")
        self.assertEqual(result, FileInfo("real/file", 3, file.stat().st_mtime_ns, file.stat().st_ino))
        for relative in ("../outside", "/absolute", "real/../real/file", "alias/file", "linkedfile", "real", "missing", "bad\nname"):
            with self.subTest(relative=relative):
                with self.assertRaises(ScannerError):
                    safe_stat(str(self.source_root), relative)

    def test_safe_open_reads_an_ordinary_file_and_closes_after_errors(self):
        self.create("照片/ordinary.txt", b"content")
        with safe_open(str(self.source_root), "照片/ordinary.txt") as stream:
            self.assertEqual(stream.read(), b"content")
        self.assertTrue(stream.closed)
        with self.assertRaisesRegex(RuntimeError, "interrupted consumer"):
            with safe_open(str(self.source_root), "照片/ordinary.txt") as failed_stream:
                raise RuntimeError("interrupted consumer")
        self.assertTrue(failed_stream.closed)

    def test_safe_open_rejects_traversal_directories_and_links(self):
        file = self.create("real/file", b"abc")
        (self.source_root / "alias").symlink_to(self.source_root / "real", target_is_directory=True)
        (self.source_root / "linkedfile").symlink_to(file)
        for relative in ("../outside", "/absolute", "real/../real/file", "alias/file", "linkedfile", "real", "missing", "bad\nname"):
            with self.subTest(relative=relative), self.assertRaises(ScannerError):
                with safe_open(str(self.source_root), relative):
                    self.fail("unsafe path must not open")

    def test_hardlinks_are_distinct_paths(self):
        file = self.create("one")
        os.link(file, self.source_root / "two")
        records, _ = self.scan()
        self.assertEqual(set(records), {"one", "two"})
        self.assertEqual(records["one"].inode, records["two"].inode)


if __name__ == "__main__":
    unittest.main()
