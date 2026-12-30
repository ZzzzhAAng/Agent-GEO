"""旧任务图的单页角色路由和候选版本。"""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from agentgeo.agents.task_graph import (
    AgentTask, AgentType, ContextPermissionError, SimpleTaskExecutor, TaskStatus,
)
from agentgeo.llm import BudgetTracker

from tests.fixtures.assets import make_version
from tests.fixtures.entities import build_entity_task
from tests.fixtures.samples import QUESTION


class PageDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.diagnosis = AsyncMock()
        self.optimization = AsyncMock()
        self.verification = AsyncMock()
        self.executor = SimpleTaskExecutor(
            diagnosis=self.diagnosis, optimization=self.optimization, verification=self.verification,
            budget=BudgetTracker(build_entity_task().budget),
        )
        self.context = self.executor.context
        self.target = make_version()
        self.context.put("query", QUESTION)
        self.context.put("target", self.target)
        self.context.put("approved_facts", ())
        self.tools = frozenset({"structure_optimization"})

    def job(self, role, ref, **kwargs):
        return AgentTask(
            task_id="legacy", agent=role, input_refs=("query", "target", "approved_facts", ref),
            allowed_tools=self.tools, **kwargs,
        )

    async def test_diagnosis_uses_legacy_evidence_and_output_ref(self):
        self.context.put("evidence", "旧版证据")
        self.diagnosis.diagnose_from_evidence.return_value = "缺口"
        result = await self.executor.execute_task(self.job(AgentType.DIAGNOSIS, "evidence"))
        self.assertEqual(result.output_refs, ("diagnosis",))
        self.assertEqual(self.context.get("diagnosis"), "缺口")
        self.diagnosis.diagnose_from_evidence.assert_awaited_once_with(
            query=QUESTION, target=self.target, evidence="旧版证据", approved_facts=(), allowed_tools=self.tools,
        )

    async def test_edit_and_verification_preserve_two_outputs_and_parent(self):
        self.context.put("action_plan", SimpleNamespace(selected_tool="structure_optimization"))
        attempt = SimpleNamespace(candidate_html="<p>新版</p>", decision="工具", key_changes=("拆分",))
        self.optimization.generate_from_plan.return_value = attempt
        generated = await self.executor.execute_task(self.job(AgentType.OPTIMIZATION, "action_plan"))
        self.assertEqual(generated.output_refs, ("attempt",))
        self.verification.verify.return_value = "通过"
        result = await self.executor.execute_task(self.job(AgentType.VERIFICATION, "attempt"))
        self.assertEqual(result.output_refs, ("verification", "candidate"))
        self.assertEqual(self.context.get("verification"), "通过")
        candidate = self.context.get("candidate")
        self.assertEqual(candidate.version_id, "v0:legacy:candidate")
        self.assertEqual(candidate.version_number, self.target.version_number + 1)
        self.assertEqual(candidate.parent_version_id, self.target.version_id)
        self.assertEqual(candidate.entity_id, self.target.entity_id)
        self.assertEqual(candidate.html, attempt.candidate_html)
        self.verification.verify.assert_awaited_once_with(
            query=QUESTION, original=self.target, candidate_html=attempt.candidate_html,
            tool_decision=attempt.decision, approved_facts=(), key_changes=attempt.key_changes,
        )

    async def test_old_grants_are_intersected_and_frozen_retired_actions_are_never_reassigned(self):
        self.tools = frozenset({"intent_realignment", "entity_injection"})
        self.context.put("evidence", "证据")
        self.diagnosis.diagnose_from_evidence.return_value = "缺口"
        result = await self.executor.execute_task(self.job(AgentType.DIAGNOSIS, "evidence"))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(self.diagnosis.diagnose_from_evidence.await_args.kwargs["allowed_tools"],
                         {"entity_injection"})
        self.context.put("action_plan", SimpleNamespace(selected_tool="intent_realignment"))
        result = await self.executor.execute_task(self.job(AgentType.OPTIMIZATION, "action_plan"))
        self.assertEqual(result.status, TaskStatus.REJECTED)
        self.optimization.generate_from_plan.assert_not_awaited()
        self.tools = frozenset({"data_serialization"})
        result = await self.executor.execute_task(self.job(AgentType.DIAGNOSIS, "evidence"))
        self.assertEqual(result.status, TaskStatus.REJECTED)
        self.assertIn("已退役", result.error)
        self.assertEqual(self.diagnosis.diagnose_from_evidence.await_count, 1)

    async def test_holdout_restriction_propagates_to_both_page_outputs(self):
        attempt = SimpleNamespace(candidate_html="<p>新版</p>", decision="工具", key_changes=())
        self.context.put("attempt", attempt, holdout=True)
        job = self.job(AgentType.VERIFICATION, "attempt")
        self.assertEqual((await self.executor.execute_task(job)).status, TaskStatus.REJECTED)
        self.verification.verify.assert_not_awaited()
        result = await self.executor.execute_task(self.job(AgentType.VERIFICATION, "attempt", can_access_holdout=True))
        self.assertEqual(result.output_refs, ("verification", "candidate"))
        for ref in result.output_refs:
            with self.assertRaises(ContextPermissionError):
                self.context.get(ref)

    async def test_missing_entity_cannot_downgrade_to_page_task(self):
        self.context.put("evidence", "旧版证据")
        job = self.job(AgentType.DIAGNOSIS, "evidence", schema_version="entity-v1")
        result = await self.executor.execute_task(job)
        self.assertEqual(result.status, TaskStatus.REJECTED)
        self.diagnosis.diagnose_from_evidence.assert_not_awaited()
        self.assertFalse(self.context.has("diagnosis"))
