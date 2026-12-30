"""用全新解释器验证导入范围，不依赖父进程中其他测试的导入顺序。"""
from importlib import import_module
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class LazyExports(unittest.TestCase):
    def check_imports(self, code, *, absent=()):
        script = f"""
import sys

{code}

for prefix in {absent!r}:
    name = 'agentgeo.' + prefix
    loaded = [key for key in sys.modules if key == name or key.startswith(name + '.')]
    assert not loaded, loaded
"""
        subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, check=True)

    def test_inspecting_exports_is_lazy_and_access_caches_the_implementation(self):
        self.check_imports("""
from agentgeo import agents, optimization, providers
assert 'PageMasterAgent' in dir(agents)
assert 'ModelPatchGenerator' in dir(optimization)
assert 'ArkAdapter' in providers.__all__ and 'ArkAdapter' in dir(providers)
assert 'ArkAdapter' not in vars(providers)
assert 'agentgeo.providers.ark' not in sys.modules
assert not hasattr(providers, 'unknown_adapter')
adapter = providers.ArkAdapter
from agentgeo.providers.ark import ArkAdapter
assert adapter is ArkAdapter is vars(providers)['ArkAdapter']
""", absent=("page", "agents.adapters", "optimization.execution", "orchestration"))

    def test_channel_contracts_do_not_load_vendor_or_measurement_workflows(self):
        self.check_imports("""
from agentgeo.providers import ChannelAdapter
from agentgeo.providers.base import ChannelAdapter as BaseAdapter
from agentgeo.measurement import VisibilitySample
from agentgeo.measurement.contracts import VisibilitySample as Sample
assert ChannelAdapter is BaseAdapter and VisibilitySample is Sample
""", absent=(
            "providers.ark", "llm", "measurement.diagnosis", "measurement.retrieval",
            "measurement.retest", "measurement.sampling", "projects.service", "projects.store",
        ))

    def test_input_contracts_are_independent_of_implementations(self):
        self.check_imports("""
from agentgeo.question_bank import QuestionCandidate
from agentgeo.llm import TokenPricing
from agentgeo.projects import TaskDocument
from agentgeo.agents import DecisionThresholds, FailureAttribution
from agentgeo.agents.contracts import VerificationDecision
from agentgeo.core import VerificationDecision as Shared
assert VerificationDecision is Shared
""", absent=(
            "question_bank.validation", "question_bank.review", "question_bank.generator",
            "question_bank.model_generator", "projects.store", "projects.service", "projects.release",
            "llm.budget_ledger", "llm.factory", "llm.openai_compatible", "agents.adapters",
            "optimization", "measurement", "tools", "page", "orchestration",
        ))

    def test_planning_and_execution_do_not_load_verification(self):
        self.check_imports("""
from agentgeo.optimization import EntityOptimizationPlan
assert 'agentgeo.optimization.planning.planner' not in sys.modules
assert 'agentgeo.optimization.execution' not in sys.modules
from agentgeo.optimization.execution import EntityExecutionResult
assert 'agentgeo.optimization.execution.executor' not in sys.modules
assert 'agentgeo.measurement' not in sys.modules
from agentgeo.optimization import EntityActionExecutor, EntityOptimizationPlanner
EntityActionExecutor()
EntityOptimizationPlanner()
""", absent=("optimization.verification", "agents", "orchestration", "page", "tools"))

    def test_legacy_task_graph_does_not_start_either_workflow(self):
        self.check_imports("""
from agentgeo.agents.task_graph import SimpleTaskExecutor
from agentgeo.orchestration import SimpleTaskExecutor as Current
assert SimpleTaskExecutor is Current
""", absent=(
            "orchestration.master", "orchestration.dispatcher", "orchestration.scope",
            "orchestration.entity_dispatch", "orchestration.page_dispatch",
            "orchestration.workflows", "agents.adapters", "measurement", "optimization", "page",
        ))

    def test_scope_and_master_do_not_start_roles_or_load_tools(self):
        self.check_imports("""
from agentgeo.orchestration import EntityRunScope
assert 'agentgeo.orchestration.master' not in sys.modules
assert 'agentgeo.optimization' not in sys.modules
assert 'agentgeo.projects.service' not in sys.modules
from agentgeo.orchestration import EnterpriseMasterAgent
""", absent=(
            "orchestration.workflows", "tools", "agents.adapters", "agents.optimization",
            "agents.verification", "measurement.retest.runner", "optimization.execution.executor",
            "optimization.verification.verifier", "providers", "page",
        ))

    def test_single_entity_step_loads_only_the_requested_role(self):
        self.check_imports("""
import asyncio
import json
from pathlib import Path

from pydantic import TypeAdapter

from agentgeo.llm import BudgetTracker
from agentgeo.measurement import ObservedAnswer
from agentgeo.orchestration import AgentType, TaskStatus
from agentgeo.orchestration.dispatcher import build_dispatch, dispatch
from agentgeo.orchestration.scope import EntityRunScope
from agentgeo.projects import TaskDocument

doc = TaskDocument.model_validate_json(Path("tests/fixtures/approved_task_pre_r01.json").read_text())
scope = EntityRunScope.load(doc)
answers = TypeAdapter(tuple[ObservedAnswer, ...]).validate_json(doc.artifacts["answers"])
executor, job = build_dispatch(
    doc=doc, scope=scope, role=AgentType.DIAGNOSIS,
    inputs={"answers": answers, "fact_ids": scope.relevant_fact_ids}, attempt=1, models={},
    budget=BudgetTracker(scope.task.budget), tools=frozenset(),
)
assert 'agentgeo.agents.diagnosis' in sys.modules
status, result, step = asyncio.run(dispatch(executor, job))
assert status == TaskStatus.SUCCESS and len(result) == len(answers)
ref, = step["artifacts"]
assert json.loads(step["artifacts"][ref]) == json.loads(doc.artifacts[ref])
""", absent=(
            "agents.strategy", "agents.optimization", "agents.verification", "agents.decision",
            "agents.adapters", "tools", "optimization.execution.executor", "page",
        ))

    def test_rule_edit_does_not_initialize_model_tools(self):
        self.check_imports("""
import asyncio
from agentgeo.agents import OptimizationAgent
from agentgeo.llm import BudgetTracker
from tests.fixtures.entities import build_entity_task
from tests.fixtures.projects import action_plan

task = build_entity_task()
agent = OptimizationAgent(None, BudgetTracker(task.budget))
result = asyncio.run(agent.generate_entity(
    task=task, plan=action_plan(task),
    allowed_tools={"edit_existing_asset", "approved_fact_insertion"},
))
assert result.status == "completed" and len(result.patch_records) == 1
assert "agentgeo.tools" not in sys.modules
from agentgeo.tools.executor import ToolExecutor
assert ToolExecutor().get_tool("entity_injection") is not None
""")

    def test_local_editor_and_default_registry_do_not_load_preprocessing_or_page(self):
        self.check_imports("""
from agentgeo.tools.facts.correction import locate_correction
assert "langchain_core" not in sys.modules
from agentgeo.tools import registry
assert registry.get_tool("entity_injection") is not None
""", absent=("tools.NoiseIsolator", "page"))

    def test_public_package_exports_are_resolvable(self):
        for path in sorted((ROOT / "agentgeo").rglob("__init__.py")):
            package = import_module(".".join(path.parent.relative_to(ROOT).parts))
            names = getattr(package, "__all__", ())
            with self.subTest(package=package.__name__):
                self.assertEqual(len(names), len(set(names)))
                self.assertTrue(set(names) <= set(dir(package)))
                for name in names:
                    self.assertIs(getattr(package, name), getattr(package, name))
