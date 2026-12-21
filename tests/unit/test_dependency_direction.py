"""Dependency-direction guard: the platform core owns no legacy research code."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
LEGACY_OR_LOCAL_PACKAGES = {
    "geo_agent",
    "autogeo",
    "attr_evaluator",
    "optimizers",
    "query_generator",
    "utils",
    "scripts",
    "experiments",
    "tests",
}


def imported_packages(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    packages: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            packages.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            packages.add(node.module.split(".")[0])
    return packages


class DependencyDirectionTests(unittest.TestCase):
    def assert_no_imports(self, roots: list[str], forbidden: set[str]) -> None:
        violations: list[str] = []
        for root in roots:
            for path in (ROOT / root).rglob("*.py"):
                for package in sorted(imported_packages(path) & forbidden):
                    violations.append(f"{path.relative_to(ROOT)} -> {package}")
        self.assertEqual(violations, [], "发现禁止的依赖方向")

    def test_platform_does_not_import_legacy_or_experiment_code(self):
        self.assert_no_imports(["geo_platform"], LEGACY_OR_LOCAL_PACKAGES)

    def test_platform_does_not_import_caller_scripts_or_test_code(self):
        self.assert_no_imports(["geo_platform"], {"scripts", "tests", "experiments"})


if __name__ == "__main__":
    unittest.main()
