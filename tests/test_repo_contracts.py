"""Executable repository policy checks.

These checks replace a small set of CONTRIBUTING.md promises that a machine
can verify reliably: Python compatibility, source formatting, local links and
secret/runtime ignore rules.  Product guidance and judgment calls remain
outside this module.
"""

import ast
import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]

# Files that are interpreted or shipped as source.  Markdown intentionally is
# not included: prose may use trailing spaces for a hard line break.
SOURCE_SUFFIXES = frozenset({".py", ".sh", ".js", ".css", ".html", ".json", ".yml", ".yaml"})


class RepositoryContractTests(unittest.TestCase):
    def _files(self):
        for base in (ROOT / "src", ROOT / "scripts", ROOT / "tests", ROOT / ".github"):
            if not base.exists():
                continue
            yield from (path for path in base.rglob("*") if path.is_file() and path.suffix in SOURCE_SUFFIXES)

    def test_python_sources_parse_as_python_38(self):
        failures = []
        python_files = (
            list((ROOT / "src").rglob("*.py"))
            + list((ROOT / "scripts").rglob("*.py"))
            + list((ROOT / "tests").rglob("*.py"))
        )
        for path in python_files:
            try:
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=8)
            except SyntaxError as error:
                failures.append("%s:%s: %s" % (path.relative_to(ROOT), error.lineno, error.msg))
        self.assertEqual(failures, [])

    def test_source_files_are_utf8_lf_and_have_no_trailing_whitespace(self):
        failures = []
        for path in self._files():
            content = path.read_bytes()
            relative = path.relative_to(ROOT)
            if b"\r\n" in content:
                failures.append("CRLF: %s" % relative)
            if content and not content.endswith(b"\n"):
                failures.append("missing final newline: %s" % relative)
            for line_number, line in enumerate(content.splitlines(), 1):
                if line.endswith((b" ", b"\t")):
                    failures.append("trailing whitespace: %s:%d" % (relative, line_number))
        self.assertEqual(failures, [])

    def test_markdown_relative_links_resolve(self):
        failures = []
        markdown = list(ROOT.glob("*.md")) + list((ROOT / "docs").rglob("*.md"))
        markdown += list((ROOT / ".github").rglob("*.md"))
        markdown += list((ROOT / "evals").rglob("*.md"))
        for path in markdown:
            text = path.read_text(encoding="utf-8")
            for target in re.findall(r"\[[^]]*\]\(([^)]+)\)", text):
                target = target.strip().split("#", 1)[0].split("?", 1)[0]
                if not target or target.startswith(("http:", "https:", "mailto:", "/")):
                    continue
                if not (path.parent / target).resolve().exists():
                    failures.append("%s -> %s" % (path.relative_to(ROOT), target))
        self.assertEqual(failures, [])

    def test_gitignore_covers_private_and_runtime_inputs(self):
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        required_patterns = (
            "private/", "analysis/", "config.json", "rclone.conf", "*.web-token",
            "*.db", "*.db-wal", "*.db-shm", "*.log",
        )
        missing = [pattern for pattern in required_patterns if pattern not in ignore.splitlines()]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
