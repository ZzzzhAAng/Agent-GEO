"""FAQ 与摘要各自从批准事实核验，截断必须有可重放的沙箱记录。"""
import unittest

from bs4 import BeautifulSoup

from agentgeo import agents, llm, measurement, optimization
from agentgeo.optimization.verification.structure_checks import check_structure
from tests.fixtures.assets import replace_text, with_assets
from tests.fixtures.entities import build_entity_task, change, with_scope
from tests.fixtures.projects import action_plan
from tests.fixtures.samples import baseline


class ContentStructure(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        task = with_scope(build_entity_task(), conditions=["企业版"])
        page = replace_text(task.snapshot.asset("product"),
                            "<article><h1>甲产品</h1><p>使用说明</p><p>甲产品企业版支持私有化部署。</p>"
                            "<p><a href='/guide'>文档</a></p></article>")
        self.task = change(with_assets(task, page), allowed_edit_tools=["bluf_optimization"])
        answer = change(baseline()[0], claims=(), answer_text="暂无资料")
        corpus = measurement.build_frozen_corpus(
            snapshot=self.task.snapshot, as_of=self.task.as_of,
            config=measurement.RetrievalConfig(max_context_chars=5))
        self.diagnosis = measurement.diagnose_answer(
            task=self.task, answer=answer, corpus=corpus, retrieval=measurement.retrieve(corpus, answer.query_text),
            relevant_fact_ids=("f",), target_entity_id="a")
        self.budget = llm.BudgetTracker(self.task.budget)

    async def plan(self, diagnosis):
        return await agents.StrategyPlanningAgent(None, self.budget).plan_entity(
            task=self.task, diagnoses=[diagnosis], edit_tool="auto", allowed_edit_tools={"bluf_optimization"})

    async def test_truncation_uses_exact_offsets_and_no_model(self):
        plan = await self.plan(self.diagnosis)
        action, = plan.actions
        self.assertEqual((action.edit_tool, action.budget_cap.max_model_calls), ("bluf_optimization", 0))
        span, = action.excerpts
        self.assertGreater(span.end, span.visible_end)
        result = await agents.OptimizationAgent(None, self.budget).generate_entity(
            task=self.task, plan=plan, allowed_tools={"edit_existing_asset", "bluf_optimization"})
        self.assertEqual((result.status, result.resource_usage.model_calls_used), ("completed", 0))
        page = result.candidate_snapshot.asset("product")
        soup = BeautifulSoup(page.active_version.content, "html.parser")
        self.assertEqual(soup.select_one("h1 + .geo-summary-box").text, "甲产品企业版支持私有化部署。")
        self.assertEqual(soup.a["href"], "/guide")
        check = await optimization.EntityGroupVerifier().verify(task=self.task, execution=result)
        self.assertIsNotNone(check.approval, check.findings)
        for old, new in (("企业版", ""), ("使用说明", "额外声明")):
            issues = check_structure(self.task, result.actions[0], result.patch_records[0],
                                     self.task.snapshot.asset("product").active_version.content,
                                     page.active_version.content.replace(old, new, 1),
                                     self.task.facts_for_generation())
            self.assertTrue(issues)

    async def test_ambiguous_or_natural_evidence_never_becomes_a_truncation_edit(self):
        gap = self.diagnosis.gaps[-1]
        self.assertEqual(gap.category, "context_truncation")
        fact, hit, chunk = gap.evidence
        for evidence in ([fact, hit], [fact, change(hit, visible_chars=200), chunk],
                         [fact, hit, change(chunk, start=chunk.start - 1)], [fact, hit, hit, chunk]):
            bad = change(self.diagnosis, gaps=[change(gap, evidence=evidence)])
            self.assertFalse((await self.plan(bad)).actions)
        self.assertFalse((await self.plan(change(self.diagnosis, measurement_mode="natural"))).actions)

    async def test_hidden_text_or_an_adjacent_exception_cannot_be_promoted(self):
        answer = change(baseline()[0], claims=(), answer_text="暂无资料")
        for body in ("<div hidden><p>甲产品企业版支持私有化部署。</p></div>",
                     "<p>甲产品企业版支持私有化部署，但试用期间除外。</p>"):
            page = replace_text(self.task.snapshot.asset("product"), "<p>使用说明</p>" + body)
            self.task = with_assets(self.task, page)
            corpus = measurement.build_frozen_corpus(
                snapshot=self.task.snapshot, as_of=self.task.as_of,
                config=measurement.RetrievalConfig(max_context_chars=2))
            diagnosis = measurement.diagnose_answer(
                task=self.task, answer=answer, corpus=corpus, retrieval=measurement.retrieve(corpus, answer.query_text),
                relevant_fact_ids=("f",), target_entity_id="a")
            self.assertFalse((await self.plan(diagnosis)).actions)

    async def test_approved_question_and_scope_survive_and_identical_faq_is_not_recreated(self):
        task = change(self.task, allowed_actions=["create_asset"], authorized_asset_ids=[])
        plan = action_plan(task, "create_asset")
        executor = optimization.EntityActionExecutor()
        result = await executor.execute(task=task, plan=plan)
        patch, = result.patch_records
        page = result.candidate_snapshot.asset(patch.asset_id).active_version.content
        self.assertIn("甲产品的部署方式是什么？", page)
        self.assertIn("条件：企业版", page)
        self.assertNotIn(task.intent_clusters[0].queries[0].text, page)
        check = await optimization.EntityGroupVerifier().verify(task=task, execution=result)
        self.assertIsNotNone(check.approval, check.findings)
        self.assertTrue(check_structure(task, result.actions[0], patch, "", page.replace("部署方式是什么", "价格是多少"),
                                        task.facts_for_generation()))
        repeated = await executor.execute(task=change(task, snapshot=result.candidate_snapshot), plan=plan)
        self.assertEqual(repeated.stop_reason, "no_content_change")
