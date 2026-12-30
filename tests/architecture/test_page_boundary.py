"""单页的引用停止条件仅适用于历史实验。"""
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock

from agentgeo import agents, optimization, page
from agentgeo.agents.base import AgentOutputError
from agentgeo.agents.contracts import ActionPlan, AssessmentOutcome, ToolDecision
from agentgeo.agents.master_agent import MasterAgent
from agentgeo.core import OptimizationTask, QueryItem
from agentgeo.llm import BudgetTracker
from agentgeo.optimization.page_contracts import PageOptimizationResult
from agentgeo.optimization.page_coordinator import PageOptimizationCoordinator
from agentgeo.orchestration import EnterpriseMasterAgent
from tests.fixtures.assets import make_snapshot, make_version
from tests.fixtures.entities import build_entity_task, make_fact


def legacy_task():
    return OptimizationTask(
        task_id="page", entity_id="yunheng", original_version=make_version(), competitors=(make_snapshot(),),
        queries=(QueryItem(query_id="q1", text="支持私有化部署吗？"),), query_set_version="v1",
        model_refs=dict(assessment="local", diagnosis="local", optimization="local", verification="local"),
        approved_facts=(make_fact(),), budget=build_entity_task().budget,
        allowed_tools={"structure_optimization", "intent_realignment"}, protocol_version="m0.2-v1",
    )


class PageBoundary(unittest.IsolatedAsyncioTestCase):
    def test_old_imports_resolve_to_page_types(self):
        self.assertIs(agents.PageMasterAgent, page.MasterAgent)
        self.assertIs(agents.MasterAgent, MasterAgent)
        self.assertIs(MasterAgent, page.MasterAgent)
        self.assertIsNot(MasterAgent, EnterpriseMasterAgent)
        self.assertIs(AssessmentOutcome, page.AssessmentOutcome)
        self.assertIs(agents.OptimizationResult, page.OptimizationResult)
        self.assertIs(PageOptimizationResult, page.PageOptimizationResult)
        self.assertIs(PageOptimizationCoordinator, page.PageOptimizationCoordinator)
        self.assertIs(optimization.VersionManager, page.VersionManager)

    def test_enterprise_import_does_not_load_page(self):
        subprocess.run([sys.executable, "-c", """
import sys
from agentgeo.orchestration import EnterpriseMasterAgent
assert 'agentgeo.page' not in sys.modules
assert 'agentgeo.orchestration.page_dispatch' not in sys.modules
"""], check=True)

    def test_retired_decisions_can_be_read_in_archives_but_cannot_be_selected(self):
        for name in ("intent_realignment", "data_serialization"):
            record = dict(tool_name=name, target_chunk_index=0, reasoning="旧单页实验", fact_ids=[])
            version = make_version()
            result = page.OptimizationResult(
                task_id="old", query_id="q", status="verification_rejected", stop_reason="verification_reject",
                original_version=version, selected_version=version, tool_decision=record,
                assessment_before=AssessmentOutcome(status="ok", answer="原答"),
            )
            archived = page.OptimizationResult.model_validate_json(result.model_dump_json())
            self.assertEqual(archived.tool_decision.tool_name, name)
            with self.assertRaises(ValueError):
                ToolDecision.model_validate(record)
            with self.assertRaises(ValueError):
                ActionPlan(plan_id="plan", query_id="q", target_gap="缺口", selected_tool=name)

    def test_entity_dispatch_does_not_load_page_adapter(self):
        subprocess.run([sys.executable, "-c", """
import asyncio
import sys
from agentgeo.orchestration import AgentTask, AgentType, ExecutionContext, SimpleTaskExecutor, TaskStatus
from agentgeo.llm import BudgetTracker
from tests.fixtures.entities import build_entity_task

task = build_entity_task()
context = ExecutionContext(entity_id="a")
context.put("entity_task", task)
context.put("execution", "candidate")

class Verifier:
    async def verify_entity(self, *, task, execution):
        return execution

executor = SimpleTaskExecutor(context=context, budget=BudgetTracker(task.budget),
                              verification=Verifier(), diagnosis=None, optimization=None)
job = AgentTask(task_id="check", agent=AgentType.VERIFICATION, input_refs=context.refs(), entity_id="a")
result = asyncio.run(executor.execute_task(job))
assert result.status == TaskStatus.SUCCESS, result
assert result.output_refs == ("verification",)
assert "agentgeo.orchestration.page_dispatch" not in sys.modules
assert "agentgeo.page" not in sys.modules
"""], check=True)

    async def test_citation_can_stop_page_experiment(self):
        evaluator = AsyncMock()
        evaluator.assess.return_value = AssessmentOutcome(status="ok", is_cited=True, answer="甲产品不支持私有化部署")
        diagnosis = AsyncMock()
        master = MasterAgent(page.AssessmentAgent(evaluator), diagnosis, None, None)
        result = await master.execute(legacy_task())
        self.assertEqual(result.stop_reason, "baseline_already_cited")
        diagnosis.diagnose.assert_not_awaited()

    async def test_missing_grant_stops_old_page_without_an_agent_failure_or_fallback(self):
        task = legacy_task()
        assessment, diagnosis, editor = AsyncMock(), AsyncMock(), AsyncMock()
        assessment.assess.return_value = AssessmentOutcome(status="ok", answer="未说明")
        diagnosis.diagnose.return_value = agents.DiagnosisDecision(
            action="edit", root_cause="SEMANTIC_IRRELEVANCE", key_deficiency="部署范围",
            explanation="适用版本含糊", required_fact_ids=("f_deployment",),
        )
        master = MasterAgent(assessment, diagnosis, editor, None)
        result = await page.IterativeOptimizationCoordinator(master).run(task)
        self.assertEqual((result.status, result.stop_reason), ("no_change", "no_authorized_tool"))
        self.assertEqual(result.selected_version, task.original_version)
        self.assertFalse(result.errors)
        self.assertEqual(diagnosis.diagnose.await_args.kwargs["allowed_tools"], {"structure_optimization"})
        editor.optimize.assert_not_awaited()

    async def test_page_verification_does_not_forward_unselected_private_facts(self):
        task, model = legacy_task(), AsyncMock()
        verifier = agents.VerificationAgent(model, BudgetTracker(task.budget))
        with self.assertRaisesRegex(AgentOutputError, "未批准公开"):
            await verifier.verify(
                query=task.queries[0], original=task.original_version,
                candidate_html=task.original_version.html.replace("云衡ERP", "<strong>云衡ERP</strong>"),
                tool_decision=ToolDecision(tool_name="structure_optimization", target_chunk_index=0, reasoning="排版"),
                approved_facts=(make_fact(visibility="internal"),), key_changes=(),
            )
        model.ainvoke.assert_not_awaited()
