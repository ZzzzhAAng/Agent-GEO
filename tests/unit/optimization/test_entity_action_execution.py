"""行动选择与生成权限。"""
from __future__ import annotations

import unittest

from agentgeo import agents, llm, optimization

from tests.fixtures.entities import NOW, build_entity_task, change, conflict_task
from tests.fixtures.projects import action_plan
from tests.fixtures.samples import baseline


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_site_priority_and_model_cannot_expand_authorization(self):
        task = conflict_task("owned_editable")
        manual = task.snapshot.asset("manual")
        task = task.model_copy(update={
            "snapshot": task.snapshot.model_copy(update={
                "assets": (manual.model_copy(update={
                    "versions": task.snapshot.asset("product").versions,
                    "active_version_id": task.snapshot.asset("product").active_version_id,
                }), task.snapshot.asset("product")),
            }),
        })
        # 两个同等的自有资产都在许可内，缺少直接指向手册的冲突证据。
        diagnoses = agents.DiagnosisAgent.diagnose_entity(
            task=task, answers=baseline(), relevant_fact_ids={"q1": ("f",)},
        )
        planner = optimization.EntityOptimizationPlanner()
        plan = planner.plan(task=task, diagnoses=diagnoses)
        self.assertEqual(plan.actions[0].target_asset_id, "product")
        with self.assertRaises(ValueError):
            planner.plan(task=task, diagnoses=diagnoses, action_order=["new-action"])
        agent = agents.OptimizationAgent(None, llm.BudgetTracker(task.budget))
        with self.assertRaises(PermissionError):
            await agent.generate_entity(task=task, plan=plan, allowed_tools=frozenset())


class ActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.task = conflict_task("external_read_only")
        self.task = change(self.task, allowed_actions=["edit_existing_asset", "create_asset",
                                                       "collect_evidence", "external_correction"])

    async def run_action(self, kind, **kwargs):
        plan = action_plan(self.task, kind, **kwargs)
        return await optimization.EntityActionExecutor().execute(task=self.task, plan=plan, now=NOW)

    async def test_edit_preserves_base_and_binds_usage(self):
        result = await self.run_action("edit_existing_asset")
        old = self.task.snapshot.asset("product")
        updated = result.candidate_snapshot.asset("product")
        patch, = result.patch_records
        self.assertEqual(updated.versions[:-1], old.versions)
        self.assertEqual(patch.base_version_id, old.active_version_id)
        self.assertEqual(patch.new_content_sha256, updated.active_version.content_sha256)
        self.assertEqual(result.resource_usage.tool_calls_used, 1)
        self.assertEqual(result.resource_usage, result.actions[0].resource_usage)

    async def test_faq_has_independent_version_and_facts(self):
        result = await self.run_action("create_asset")
        patch, = result.patch_records
        faq = result.candidate_snapshot.asset(patch.asset_id)
        self.assertEqual((faq.kind, faq.fact_ids), ("faq", ("f",)))
        self.assertIsNone(patch.base_version_id)
        self.assertEqual(len(faq.versions), 1)
        self.assertEqual(result.candidate_snapshot.assets[:-1], self.task.snapshot.assets)

    async def test_request_is_not_a_patch(self):
        result = await self.run_action("collect_evidence")
        request, = result.evidence_requests
        self.assertEqual(request.request_id, result.actions[0].artifact_id)
        self.assertTrue(request.required_materials)
        self.assertEqual(result.resource_usage.rounds_used, 1)
        self.assertEqual(result.resource_usage.tool_calls_used, 0)
        self.assertIsNone(result.candidate_snapshot)

    async def test_correction_is_a_draft_for_an_external_asset(self):
        result = await self.run_action("external_correction")
        ticket, = result.correction_tickets
        self.assertEqual(ticket.target_asset_id, "manual")
        self.assertEqual(ticket.status, "draft_not_sent")
        self.assertFalse(result.verification_ready)
        self.assertEqual(ticket.ticket_id, result.actions[0].artifact_id)

    async def test_all_actions_recheck_facts_and_budget_before_work(self):
        cap = optimization.ActionBudgetCap(max_rounds=0, max_tool_calls=0, max_tokens=0, max_model_calls=0)
        for kind in self.task.allowed_actions:
            with self.subTest(kind=kind):
                result = await self.run_action(kind.value, cap=cap)
                self.assertEqual(result.stop_reason, "action_budget_exceeded")
                self.assertEqual(result.resource_usage, optimization.ResourceUsage())
                missing = await self.run_action(kind.value, fact_ids=("unknown",))
                self.assertEqual(missing.stop_reason, "facts_not_available")
                self.assertFalse(missing.verification_ready)

    async def test_direct_proposals_cannot_hide_use_above_action_cap(self):
        task = build_entity_task()
        tracker = llm.BudgetTracker(task.budget)
        proposal = optimization.PatchProposal(
            content="甲产品支持私有化部署", summary="外部候选", generator_version="fixture",
            fact_ids=("f",), usage=optimization.ResourceUsage(model_calls_used=2),
        )
        result = await optimization.EntityActionExecutor(budget=tracker).execute(
            task=task, plan=action_plan(task), proposals={"a": proposal},
        )
        self.assertEqual(result.stop_reason, "action_budget_exceeded")
        self.assertEqual(result.resource_usage, proposal.usage)
        self.assertIsNone(result.candidate_snapshot)
        self.assertEqual(tracker.snapshot().tool_calls_used, 0)
