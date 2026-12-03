"""Machine-enforced module boundaries and import hygiene."""

import ast
import importlib.util
import pathlib
import re
import sys
import sysconfig
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "sync_scanner"

# This matrix is the executable version of docs/architecture/README.md.
# Add a module and its allowed first-party dependencies here in the same change
# as the new module; the exact match prevents accidental reverse imports.
EXPECTED = {
    "__init__": [],
    "__main__": ["cli"],
    "adoption": ["cloudsync", "domain", "errors", "identity", "paths", "scanner"],
    "change_guard": ["config", "errors"],
    "cli": ["config", "db", "errors", "preflight", "rclone", "rotation", "runtime", "scanner", "service", "web"],
    "cloudsync": ["errors", "fsutil"],
    "config": ["errors", "limits", "paths"],
    "db": ["errors", "identity", "scanner", "schema"],
    "deletion": ["errors", "identity", "scanner"],
    "diagnostics": [],
    "domain": [],
    "endpoint_migration": ["config", "db", "errors", "fsutil", "identity", "runtime", "schema"],
    "errors": [],
    "fsutil": [],
    "identity": ["errors"],
    "limits": [],
    "maintenance": [],
    "paths": [],
    "planning": ["config", "deletion", "domain", "identity"],
    "preflight": ["db", "errors", "identity", "rclone", "scanner"],
    "rclone": ["config", "diagnostics", "errors", "identity", "limits", "paths"],
    "retry": ["config", "identity"],
    "rotation": ["errors"],
    "run_budget": ["config", "limits"],
    "runtime": ["errors"],
    "scanner": ["config", "errors", "paths"],
    "schema": [],
    "service": ["adoption", "change_guard", "config", "domain", "maintenance", "planning", "retry", "status", "transfer", "verification"],
    "status": ["change_guard", "config", "identity", "retry"],
    "transfer": ["config", "deletion", "diagnostics", "domain", "errors", "identity", "planning", "rclone", "rotation", "run_budget", "scanner"],
    "verification": ["domain", "errors", "identity", "scanner"],
    "web": ["errors", "web_data"],
    "web_data": ["config", "db", "diagnostics", "errors", "limits", "rotation", "runtime", "status"],
}


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    first_party = set()
    all_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                if node.module:
                    first_party.add(node.module.split(".")[0])
                else:
                    first_party.update(alias.name.split(".")[0] for alias in node.names)
            elif node.level == 0 and node.module:
                all_names.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            all_names.update(alias.name.split(".")[0] for alias in node.names)
    return first_party, all_names


class ArchitectureTests(unittest.TestCase):
    def test_dependency_matrix_matches_architecture_map(self):
        actual = {path.stem: sorted(_imports(path)[0]) for path in ROOT.glob("*.py")}
        self.assertEqual(actual, {name: sorted(deps) for name, deps in EXPECTED.items()})

    def test_architecture_map_lists_every_module(self):
        text = (ROOT.parent.parent / "docs/architecture/README.md").read_text(encoding="utf-8")
        documented = set(re.findall(r"\| `([a-z_]+\.py)` \|", text))
        actual = {path.name for path in ROOT.glob("*.py")} - {"__init__.py", "__main__.py"}
        self.assertEqual(sorted(actual - documented), [])

    def test_import_graph_is_acyclic(self):
        graph = {path.stem: _imports(path)[0] for path in ROOT.glob("*.py")}
        visiting, visited = set(), set()

        def visit(name, trail):
            if name in visited:
                return
            self.assertNotIn(name, visiting, "import cycle: " + " -> ".join(trail + [name]))
            visiting.add(name)
            for dep in graph.get(name, ()):
                visit(dep, trail + [name])
            visiting.remove(name)
            visited.add(name)

        for name in graph:
            visit(name, [])

    def test_no_private_cross_module_imports(self):
        violations = []
        for path in ROOT.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    for alias in node.names:
                        if alias.name.startswith("_"):
                            violations.append("%s:%d imports %s" % (path.name, node.lineno, alias.name))
        self.assertEqual(violations, [])

    def test_only_schema_and_db_create_persistent_tables(self):
        violations = []
        for path in ROOT.glob("*.py"):
            if path.stem in ("schema", "db"):
                continue
            if "CREATE TABLE" in path.read_text(encoding="utf-8"):
                violations.append(path.name)
        self.assertEqual(violations, [])
        for path in ROOT.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "CREATE TEMP TABLE" in text and path.stem not in ("adoption", "db"):
                violations.append("temp:" + path.name)
        self.assertEqual(violations, [])

    def test_workflow_modules_do_not_own_sql(self):
        for name in ("planning.py", "status.py", "verification.py", "maintenance.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for keyword in ("conn.execute", "conn.executemany", "conn.executescript"):
                self.assertNotIn(keyword, text, name)

    def test_runtime_imports_are_stdlib_or_first_party(self):
        stdlib = pathlib.Path(sysconfig.get_path("stdlib")).resolve()
        third_party = []
        for path in ROOT.glob("*.py"):
            _, names = _imports(path)
            for name in names:
                if name == "sync_scanner":
                    continue
                spec = importlib.util.find_spec(name)
                if spec is None:
                    third_party.append("%s:%s (not found)" % (path.name, name))
                elif spec.origin not in (None, "built-in", "frozen"):
                    try:
                        pathlib.Path(spec.origin).resolve().relative_to(stdlib)
                    except ValueError:
                        third_party.append("%s:%s (%s)" % (path.name, name, spec.origin))
        self.assertEqual(third_party, [])

    def test_service_and_web_do_not_own_sql(self):
        for name in ("service.py", "web.py", "web_data.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for keyword in ("SELECT ", "INSERT INTO", "UPDATE ", "DELETE FROM"):
                self.assertNotIn(keyword, text, name)

    def test_service_is_a_thin_facade(self):
        path = ROOT / "service.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        service = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Service")
        methods = [node for node in service.body if isinstance(node, ast.FunctionDef)]
        public_methods = [node for node in methods if not node.name.startswith("_") and not any(isinstance(d, ast.Name) and d.id == "property" for d in node.decorator_list)]
        self.assertEqual({method.name for method in public_methods},
                         {"observe", "plan", "missing_count", "parity", "adopt", "recover", "run",
                          "scan", "retry_reset", "approve_changes", "verify", "status"})
        self.assertLessEqual(path.read_text(encoding="utf-8").count("\n"), 100)
        for method in methods:
            if method.name in ("__init__", "observe"):
                continue
            body = method.body
            self.assertLessEqual(len(body), 2, "%s must delegate to a workflow" % method.name)


if __name__ == "__main__":
    unittest.main()
