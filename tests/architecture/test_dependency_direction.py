"""检查实际运行时依赖，包括局部导入、相对导入和包导出。"""
from __future__ import annotations

import ast
import unittest
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEGACY_OR_LOCAL_PACKAGES = {
    "geo_agent", "autogeo", "attr_evaluator", "optimizers", "query_generator",
    "utils", "scripts", "experiments", "tests",
}

# 同一包内的模块也参加环检测。跨包依赖只允许指向所列服务。
ALLOWED = {
    "core": set(),
    "knowledge": {"core"},
    "llm": {"core"},
    "tools": {"core", "llm"},
    "providers": {"core", "measurement"},
    "projects": {"core"},
    "entity_factory": {"knowledge", "question_bank", "measurement"},
    "question_bank": {"core", "knowledge", "llm"},
    "measurement": {"core", "knowledge", "projects", "llm"},
    "optimization": {"core", "knowledge", "measurement", "llm"},
    "agents": {"core", "knowledge", "measurement", "optimization", "llm", "tools"},
    "page": {"core", "agents", "llm", "measurement"},
    "orchestration": {
        "core", "knowledge", "llm", "projects", "agents", "optimization",
        "measurement", "question_bank", "providers",
    },
}

# 跨层旧路径只可静态转发，不能包含业务代码或被生产代码反向引用。
FORWARDERS = {
    "knowledge.access": {"knowledge.permissions"},
    "knowledge.contracts": {
        "knowledge.entities", "knowledge.relations", "knowledge.assets", "knowledge.permissions",
        "knowledge.facts", "knowledge.snapshot", "knowledge.task",
    },
    "measurement.observation": {"measurement.evidence.observation"},
    "measurement.evidence_parsing": {"measurement.evidence.parsing"},
    "measurement.claim_checks": {"measurement.evidence.claim_checks"},
    "measurement.fact_binding": {"measurement.evidence.fact_binding"},
    "measurement.metric_policy": {"measurement.metrics.policy"},
    "measurement.paired": {"measurement.metrics.paired"},
    "measurement.retest_contracts": {"measurement.retest.contracts"},
    "orchestration.analysis": {"orchestration.workflows.decision"},
    "agents.task_graph": {"orchestration.context", "orchestration.task_executor"},
    "optimization.entity_retest": {
        "orchestration.workflows.retest", "measurement.retest.contracts", "measurement.retest.judge",
    },
    "agents.master_agent": {"page.master"},
    "agents.assessment_agent": {"page.assessment"},
    "optimization.coordinator": {"page.coordinator"},
    "optimization.page_coordinator": {"page.page_coordinator"},
    "optimization.page_contracts": {"page.contracts"},
    "optimization.version_manager": {"page.version_manager"},
    "optimization.verification.permission_checks": {"optimization.candidate_access"},
}


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")


def dependencies(tree: ast.Module, package: str, modules: set[str], redirects=None):
    """返回 (导入目标, 仅类型检查)。TYPE_CHECKING 的 else 分支仍会执行。"""
    redirects = redirects or {}
    flags, typing = {"TYPE_CHECKING"}, {"typing"}
    packages = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "typing":
            flags.update(a.asname or a.name for a in node.names if a.name == "TYPE_CHECKING")
        if isinstance(node, ast.Import):
            typing.update(a.asname or a.name for a in node.names if a.name == "typing")
            for alias in node.names:
                module = alias.name if alias.asname else alias.name.split(".")[0]
                if module in modules:
                    packages[alias.asname or module] = module
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                module = f"{base}.{alias.name}"
                if module in modules:
                    packages[alias.asname or alias.name] = module

    def visit(node, type_only=False):
        if isinstance(node, ast.If):
            test = node.test
            invert = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            if invert:
                test = test.operand
            if (isinstance(test, ast.Name) and test.id in flags or
                    isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
                    and isinstance(test.value, ast.Name) and test.value.id in typing):
                for child in node.body:
                    yield from visit(child, type_only or not invert)
                for child in node.orelse:
                    yield from visit(child, type_only or invert)
                return
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, type_only
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{base}.{alias.name}"
                yield child if child in modules else base, type_only
                if child in redirects:
                    yield redirects[child], type_only
                if alias.name == "*":
                    for name, target in redirects.items():
                        if name.rpartition(".")[0] == base:
                            yield target, type_only
        else:
            if isinstance(node, ast.Attribute):
                # import ... as opt 和 from ... import optimization as opt 的按需导出。
                attrs = []
                value = node
                while isinstance(value, ast.Attribute):
                    attrs.append(value.attr)
                    value = value.value
                if isinstance(value, ast.Name) and value.id in packages:
                    name = ".".join([packages[value.id], *reversed(attrs)])
                    if name in redirects:
                        yield redirects[name], type_only
            for child in ast.iter_child_nodes(node):
                yield from visit(child, type_only)

    yield from visit(tree)


def lazy_exports(tree):
    """只解析声明。实际引用导出名时，才把实现计入运行时依赖。"""
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        factory = ast.unparse(call.func)
        if factory == "_package_exports":
            for module, names in ast.literal_eval(call.args[1]).items():
                for name in names:
                    yield name, module
            aliases = call.args[2] if len(call.args) == 3 else None
        elif factory == "_compat_exports":
            aliases = call.args[0]
        else:
            continue
        if aliases is not None:
            for alias, target in ast.literal_eval(aliases).items():
                yield alias, target.rpartition(".")[0]


def scan(root):
    paths = {module_name(p): p for p in (ROOT / root).rglob("*.py")}
    trees = {name: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
             for name, path in paths.items()}
    redirects = {f"{name}.{alias}": target for name, tree in trees.items()
                 for alias, target in lazy_exports(tree)}
    for name, tree in trees.items():
        package = name if paths[name].name == "__init__.py" else name.rpartition(".")[0]
        for target, type_only in dependencies(tree, package, set(paths), redirects):
            yield name, target, type_only


class DependencyDirectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.imports = set(scan("agentgeo"))

    def assert_no_imports(self, forbidden):
        self.assertEqual(sorted((src, dst) for src, dst, _ in self.imports
                                if dst.split(".")[0] in forbidden), [])

    def test_platform_does_not_import_legacy_or_experiment_code(self):
        self.assert_no_imports(LEGACY_OR_LOCAL_PACKAGES)

    def test_platform_does_not_import_caller_scripts_or_test_code(self):
        self.assert_no_imports({"scripts", "tests", "experiments"})

    def test_optimization_layers_only_depend_on_earlier_contracts_and_shared_access(self):
        allowed = {
            "candidate_access": set(),
            "planning": set(),
            "execution": {"planning.contracts", "candidate_access"},
            "verification": {"execution.contracts", "planning.contracts", "candidate_access"},
        }
        prefix = "agentgeo.optimization."
        violations = []
        for src, dst, type_only in self.imports:
            if type_only or not src.startswith(prefix) or not dst.startswith(prefix):
                continue
            layer = src.removeprefix(prefix).split(".")[0]
            target = dst.removeprefix(prefix)
            if layer in allowed and target.split(".")[0] != layer and target not in allowed[layer]:
                violations.append((src, dst))
        self.assertEqual(violations, [])

    def test_sandbox_and_review_do_not_depend_on_retest_workflow(self):
        forbidden = []
        for src, dst, type_only in self.imports:
            if type_only:
                continue
            if src == "agentgeo.orchestration.sandbox" and dst.startswith("agentgeo.orchestration.workflows"):
                forbidden.append((src, dst))
            if src == "agentgeo.orchestration.workflows.review" and dst == "agentgeo.orchestration.workflows.retest":
                forbidden.append((src, dst))
        self.assertEqual(forbidden, [])

    def test_tests_do_not_import_test_modules(self):
        self.assertEqual(sorted((src, dst) for src, dst, _ in scan("tests")
                                if any(part.startswith("test_") for part in dst.split("."))), [])

    def test_runtime_boundaries_and_cycles(self):
        invalid = set()
        graph = {}
        for src, dst, type_only in self.imports:
            if type_only or not dst.startswith("agentgeo."):
                continue
            src, dst = src.removeprefix("agentgeo."), dst.removeprefix("agentgeo.")
            self.assertNotIn(dst, FORWARDERS)
            self.assertNotEqual(dst, "measurement.visibility")
            self.assertNotEqual(dst.split(".")[0], "entity_factory")
            if dst == "measurement.metrics.heuristics":
                self.assertTrue(src.startswith("entity_factory."), src)
            if src in FORWARDERS:
                self.assertIn(dst, FORWARDERS[src])
                continue
            parent, child = src.split(".")[0], dst.split(".")[0]
            # 本地事实变换只读 core 契约。禁止执行层直接访问模型、工具注册表或页面工具。
            if src == "optimization.execution.edit_asset" and dst in {
                "tools.facts.correction", "tools.facts.table", "tools.facts.linking", "tools.html.summary",
            }:
                graph.setdefault(src, set()).add(dst)
                continue
            if src.startswith("tools.facts."):
                self.assertTrue(child == "core" or dst.startswith("tools.facts."), (src, dst))
            if parent != child and child not in ALLOWED.get(parent, set()):
                invalid.add((src, dst))
            graph.setdefault(src, set()).add(dst)
        self.assertEqual(invalid, set())
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            self.fail("循环导入 " + " -> ".join(exc.args[1]))

    def test_forwarders_have_no_logic(self):
        for module in FORWARDERS:
            path = (ROOT / "agentgeo" / module.replace(".", "/")).with_suffix(".py")
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                    continue
                if isinstance(node, ast.Assign):
                    self.assertEqual(ast.unparse(node.targets[0]), "__all__")
                    self.assertIsInstance(ast.literal_eval(node.value), list)
                else:
                    self.assertIsInstance(node, ast.ImportFrom, module)

    def test_local_import_of_lazy_alias_depends_on_implementation(self):
        aliases = {"agentgeo.optimization.ModelPatchGenerator": "agentgeo.agents.adapters.patch_generator"}
        for code in (
            "def load():\n    from . import ModelPatchGenerator",
            "from agentgeo.optimization import *",
            "import agentgeo.optimization as opt\nfactory = opt.ModelPatchGenerator",
            "from agentgeo import optimization as opt\ndef load(): return opt.ModelPatchGenerator",
        ):
            with self.subTest(code=code):
                edges = dependencies(ast.parse(code), "agentgeo.optimization", {"agentgeo.optimization"}, aliases)
                self.assertIn(("agentgeo.agents.adapters.patch_generator", False), set(edges))

    def test_grouped_package_exports_count_only_when_used(self):
        package = "agentgeo.optimization"
        module = "agentgeo.optimization.verification.verifier"
        declaration = ast.parse("""
__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.optimization.verification.verifier": ("EntityGroupVerifier",),
}, {"LegacyVerifier": "agentgeo.optimization.verification.verifier.EntityGroupVerifier"})
""")
        redirects = {f"{package}.{alias}": target for alias, target in lazy_exports(declaration)}
        self.assertEqual(list(dependencies(declaration, package, {package}, redirects)), [])
        for code in (
            "from agentgeo.optimization import EntityGroupVerifier",
            "from agentgeo import optimization as opt\nverifier = opt.LegacyVerifier",
        ):
            with self.subTest(code=code):
                edges = set(dependencies(ast.parse(code), package, {package}, redirects))
                self.assertIn((module, False), edges)

    def test_import_forms_and_type_guards(self):
        tree = ast.parse("""
from typing import TYPE_CHECKING as TC
import typing as t
if TC:
    from agentgeo.agents import DiagnosisAgent
else:
    from .. import optimization
def local():
    if not t.TYPE_CHECKING:
        import agentgeo.agents.base as base
    else:
        from ..agents import contracts
from .contracts import Result
""")
        modules = {"agentgeo.optimization", "agentgeo.agents.contracts"}
        edges = set(dependencies(tree, "agentgeo.measurement", modules))
        self.assertEqual({e for e in edges if e[0].startswith("agentgeo.")}, {
            ("agentgeo.agents", True), ("agentgeo.agents.contracts", True),
            ("agentgeo.optimization", False), ("agentgeo.agents.base", False),
            ("agentgeo.measurement.contracts", False),
        })
