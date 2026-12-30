"""参数表的规划、权限、使用量、表头关联及独立核验。"""
import unittest

from agentgeo import agents, llm, measurement, optimization
from agentgeo.core.protocols import FACT_TABLE_VERSION
from agentgeo.measurement.evidence.fact_binding import bind_fact, numeric_disagreements
from agentgeo.optimization.execution.contracts import PatchProposal
from tests.fixtures.entities import build_entity_task, change
from tests.fixtures.projects import action_plan
from tests.fixtures.samples import baseline


class TableVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        task = build_entity_task(unit=True)
        record = task.snapshot.facts[0]
        first = change(record, fact=change(record.fact, applies_to_version="企业版", conditions=["年付"]))
        other = change(record, fact=change(record.fact, fact_id="g", applies_to_version="标准版", value="15"))
        self.task = change(task, snapshot=change(task.snapshot, facts=[first, other]))
        self.plan = action_plan(self.task, fact_ids=("f", "g"))
        self.budget = llm.BudgetTracker(self.task.budget)

    async def generate(self):
        return await agents.OptimizationAgent(None, self.budget).generate_entity(
            task=self.task, plan=self.plan, allowed_tools={"edit_existing_asset", "fact_table"},
        )

    async def test_two_versions_form_a_single_verifiable_edit(self):
        result = await self.generate()
        patch, = result.patch_records
        self.assertEqual((patch.fact_ids, patch.generator_version), (("f", "g"), FACT_TABLE_VERSION))
        self.assertEqual((result.resource_usage.model_calls_used, result.resource_usage.tool_calls_used), (0, 1))
        checked = await optimization.EntityGroupVerifier().verify(task=self.task, execution=result)
        self.assertIsNotNone(checked.approval, checked.findings)
        self.assertEqual(result.candidate_snapshot.asset("product").active_version.content.count("<table"), 1)

    async def test_same_value_on_another_approved_attribute_does_not_change_scope(self):
        first, other = self.task.snapshot.facts
        other = change(other, fact=change(other.fact, attribute="交付时长", value="30", applies_to_version=None))
        self.task = change(self.task, snapshot=change(self.task.snapshot, facts=[first, other]))
        self.plan = action_plan(self.task, fact_ids=("f", "g"))
        result = await self.generate()
        checked = await optimization.EntityGroupVerifier().verify(task=self.task, execution=result)
        self.assertIsNotNone(checked.approval, checked.findings)

    async def test_tampered_id_scope_unit_or_outside_content_cannot_get_credentials(self):
        result = await self.generate()
        content = result.candidate_snapshot.asset("product").active_version.content
        for old, new in (('data-fact-id="g"', 'data-fact-id="f"'), ("企业版", "标准版"),
                         ("年付", "月付"), ("30天", "30月"), ("15天", "30天"), ("ERP", "其他系统")):
            altered = content.replace(old, new)
            self.assertNotEqual(content, altered)
            proposal = PatchProposal(content=altered, summary="核对版本", generator_version=FACT_TABLE_VERSION,
                                     fact_ids=("f", "g"))
            replay = await optimization.EntityActionExecutor().execute(
                task=self.task, plan=self.plan, proposals={"a": proposal},
            )
            check = await optimization.EntityGroupVerifier().verify(task=self.task, execution=replay)
            self.assertIsNone(check.approval, old)
            self.assertTrue(any("fact_table" in f.code for f in check.findings), check.findings)

    def test_header_only_attributes_do_not_borrow_another_columns_number(self):
        task = build_entity_task(unit=True)
        fact = task.facts_for_generation()[0]
        text = measurement.render_asset_text(
            "<table><tr><th>产品</th><th>服务期限</th><th>交付周期</th></tr>"
            "<tr><td>甲产品</td><td>30天</td><td>15天</td></tr></table>")
        args = (fact, task.snapshot.catalog, ("a",))
        match, = bind_fact(text, *args)
        self.assertEqual(match.status, "support")
        self.assertFalse(numeric_disagreements(text, *args))
        changed = text.replace("30天", "15天")
        self.assertEqual(numeric_disagreements(changed, *args)[0].status, "conflict")

    async def test_planner_combines_only_authorized_rows_on_the_same_asset(self):
        task = build_entity_task()
        record = task.snapshot.facts[0]
        other = change(record, fact=change(record.fact, fact_id="g", attribute="支持期限", value="30", unit="天"))
        task = change(task, snapshot=change(task.snapshot, facts=[record, other]))
        diagnoses = agents.DiagnosisAgent.diagnose_entity(
            task=task, answers=baseline(), relevant_fact_ids={"q1": ("f",)},
        )
        first = diagnoses[0]
        gap = first.gaps[0]
        second = change(gap, gap_id="g2", fact_ids=("g",))
        diagnosis = change(first, gaps=[gap, second], actionable_gap_ids=[gap.gap_id, "g2"])
        plan = await agents.StrategyPlanningAgent(None, self.budget).plan_entity(
            task=task, diagnoses=(diagnosis,), edit_tool="fact_table",
        )
        action, = plan.actions
        self.assertEqual(action.fact_ids, ("f", "g"))
        self.assertEqual((action.budget_cap.max_tool_calls, action.budget_cap.max_model_calls), (1, 0))
