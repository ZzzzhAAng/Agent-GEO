"""工具选择贯穿授权、排序、执行与任务恢复。"""
import json
import unittest

from agentgeo import agents, llm, optimization, projects
from tests.fixtures.assets import replace_text, with_assets
from tests.fixtures.entities import change
from tests.fixtures.projects import ProductFixture, plan_for, scope_for
from tests.fixtures.samples import baseline


class ToolRouting(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def automatic(self, task, project_tools, task_tools):
        task = change(task, allowed_edit_tools=task_tools)
        plan = plan_for(task)
        return scope_for(task, edit_tool="auto"), change(
            plan, project=change(plan.project, allowed_edit_tools=project_tools),
        )

    async def test_auto_routes_a_source_conflict_and_keeps_the_selection_on_disk(self):
        page = replace_text(self.task.snapshot.assets[0], "<p>甲产品不支持私有化部署。</p>")
        scope, plan = self.automatic(with_assets(self.task, page), ["fact_correction", "bluf_optimization"],
                                     ["approved_fact_insertion", "fact_correction"])
        doc = await self.master.prepare(self.start(scope, plan), answers=baseline())
        self.assertEqual(doc.task.state, "reviewing")
        restored = self.service.load(doc.task.task_id)
        for key in ("plan", "execution"):
            action, = self.master.artifact(restored, key)["actions"]
            self.assertEqual(action["edit_tool"], "fact_correction")
            self.assertEqual(action["budget_cap"]["max_model_calls"], 0)
        name = next(k for k in doc.artifacts if k.endswith("/1/plan"))
        altered = json.loads(doc.artifacts[name])
        altered["actions"][0]["edit_tool"] = "bluf_optimization"
        forged = doc.model_copy(update={"artifacts": {**doc.artifacts, name: json.dumps(altered)}})
        with self.assertRaises(projects.TaskTransitionError):
            self.master.artifact(forged, "execution")

    async def test_disjoint_grants_do_not_fall_back_to_another_editor(self):
        scope, plan = self.automatic(self.task, ["fact_table"], ["approved_fact_insertion"])
        doc = await self.master.prepare(self.start(scope, plan), answers=baseline())
        self.assertEqual(doc.task.state, "blocked")
        self.assertEqual(self.master.artifact(doc, "plan")["deferred_gaps"][0]["reason"], "action_not_allowed")
        self.assertEqual(doc.task.usage.tool_calls, 0)

    def test_auto_requires_explicit_grants_and_fixed_mode_honors_project_limits(self):
        with self.assertRaises(ValueError):
            scope_for(self.task, edit_tool="auto").validate_plan(plan_for(self.task))
        scope, plan = self.automatic(self.task, ["fact_correction"], ["approved_fact_insertion"])
        with self.assertRaises(ValueError):
            change(scope, edit_tool="approved_fact_insertion").validate_plan(plan)
        with self.assertRaises(ValueError):
            change(self.task, allowed_edit_tools=["persuasive_rewriting"])

    async def test_different_tools_share_one_asset_version_chain_and_cannot_be_swapped(self):
        page = replace_text(self.task.snapshot.assets[0], "<p>甲产品不支持私有化部署。</p>")
        task = with_assets(self.task, page)
        first = task.snapshot.facts[0]
        second = change(first, fact=change(first.fact, fact_id="g", attribute="服务期限", value="30", unit="天"))
        tools = {"fact_table", "fact_correction"}
        task = change(task, snapshot=change(task.snapshot, facts=[first, second]), allowed_edit_tools=tools)
        diagnosis = agents.DiagnosisAgent.diagnose_entity(
            task=task, answers=baseline(), relevant_fact_ids={"q1": ("f",)})[0]
        conflict = next(g for g in diagnosis.gaps if g.category == "source_conflict")
        missing = change(conflict, gap_id="missing", category="fact_omission", fact_ids=["g"])
        diagnosis = change(diagnosis, gaps=[conflict, missing], actionable_gap_ids=[conflict.gap_id, "missing"])
        budget = llm.BudgetTracker(task.budget)
        plan = await agents.StrategyPlanningAgent(None, budget).plan_entity(
            task=task, diagnoses=(diagnosis,), edit_tool="auto", allowed_edit_tools=tools)
        self.assertEqual([a.edit_tool for a in plan.actions], ["fact_correction", "fact_table"])
        self.assertEqual((plan.budget_committed.max_tool_calls, plan.budget_committed.max_tokens), (2, 0))
        agent = agents.OptimizationAgent(None, budget)
        with self.assertRaises(PermissionError):
            await agent.generate_entity(task=task, plan=plan, allowed_tools={"edit_existing_asset", "fact_table"})
        self.assertEqual(budget.snapshot().tool_calls_used, 0)
        result = await agent.generate_entity(task=task, plan=plan, allowed_tools={"edit_existing_asset", *tools})
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.actions[1].base_version_id, result.actions[0].new_version_id)
        checked = await optimization.EntityGroupVerifier().verify(task=task, execution=result)
        self.assertIsNotNone(checked.approval, checked.findings)

    async def test_selected_model_tool_has_a_separate_nonzero_budget(self):
        task = change(self.task, allowed_edit_tools=["entity_injection"])
        diagnoses = agents.DiagnosisAgent.diagnose_entity(
            task=task, answers=baseline(), relevant_fact_ids={"q1": ("f",)})
        plan = await agents.StrategyPlanningAgent(None, llm.BudgetTracker(task.budget)).plan_entity(
            task=task, diagnoses=diagnoses, edit_tool="auto", allowed_edit_tools={"entity_injection"})
        action, = plan.actions
        self.assertEqual(action.edit_tool, "entity_injection")
        self.assertGreater(action.budget_cap.max_model_calls, 0)
        self.assertGreater(action.budget_cap.max_tokens, 0)
        result = await optimization.EntityActionExecutor().execute(task=task, plan=plan)
        self.assertEqual(result.stop_reason, "missing_editor")
