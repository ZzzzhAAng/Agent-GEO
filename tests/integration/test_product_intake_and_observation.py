"""产品接入与自然观测的反例。只使用临时任务与固定响应。"""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from agentgeo import projects
from agentgeo.core import SampleStatus, sha256_text
from agentgeo.entity_factory import generate_question_set
from agentgeo.measurement.observation import parse_claim_extraction
from agentgeo.orchestration import EnterpriseMasterAgent

from tests.fixtures.entities import NOW, change, conflict_task, profile, with_scope
from tests.fixtures.projects import ProductFixture, plan_for, scope_for
from tests.fixtures.samples import baseline


class ProductRun(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def test_product_and_usable_question_set(self):
        scope = scope_for(self.task)
        plan = plan_for(self.task)
        for project in (change(plan.project, product="乙产品"), change(plan.project, product_entity_id="b")):
            with self.assertRaises(ValueError):
                scope.validate_plan(change(plan, project=project))
        catalog = self.task.snapshot.catalog
        wrong = change(catalog, entities=[change(catalog.entities[0], kind="company"), catalog.entities[1]])
        with self.assertRaises(ValueError):
            scope_for(change(self.task, snapshot=change(self.task.snapshot, catalog=wrong)))
        with self.assertRaisesRegex(ValueError, "语义簇"):
            scope.validate_plan(plan_for(self.task, hidden=1))
        hidden = [change(q, text="甲产品有哪些优势" + q.query_id) if q.split == "hidden_validation" else q
                  for q in plan.queries.queries]
        with self.assertRaises(ValueError):
            scope.validate_plan(change(plan, queries=change(plan.queries, queries=hidden)))

    def test_questions_follow_the_current_category_and_approved_attributes(self):
        data = profile()
        for industry, category, attribute, value in (("物流", "仓储系统", "库存同步频率", "每小时一次"),
                                                     ("教育", "课程管理平台", "班级人数上限", "40人")):
            with self.subTest(category=category):
                approved = change(data.facts[0], attribute=attribute, value=value)
                pending = change(approved, fact_id="pending", attribute="未核实功能",
                                 review_status="pending_user_confirmation")
                product = change(data, facts=[approved, pending])
                questions = generate_question_set(product, industry=industry, category=category)
                discovery = [q.text for q in questions.queries if q.intent in {"discovery", "selection"}]
                self.assertTrue(discovery)
                self.assertTrue(all(category in text for text in discovery))
                fact_query, = [q for q in questions.queries if q.intent == "fact"]
                self.assertIn(attribute, fact_query.text)
                self.assertEqual(fact_query.relevant_fact_ids, (approved.fact_id,))
                self.assertFalse(any(pending.attribute in q.text for q in questions.queries))

    async def test_discovery_miss_does_not_initiate_a_patch(self):
        answers = tuple(change(a, claims=[], answer_text="推荐乙产品。") for a in baseline())
        doc = await self.master.prepare(self.start(scope_for(self.task, ())), answers=answers)
        self.assertEqual(json.loads(doc.artifacts["baseline"])["discovery"]["mentions"], 0)
        gaps = self.master.artifact(doc, "diagnoses")[0]["gaps"]
        self.assertIn("product_not_mentioned", {g["category"] for g in gaps})
        self.assertFalse(any(g["actionable"] for g in gaps))
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_wrong_subject_and_global_citations(self):
        text = "乙产品不支持私有化部署"
        data = {"claims": [dict(subject_text="甲产品", attribute="部署方式", assertion="支持私有化部署",
                               polarity="negated", quote=text, confidence=1)]}
        answers = tuple(parse_claim_extraction(data, answer_id=a.answer_id, query_id="q1",
            query_text=a.query_text, answer_text=text, status=SampleStatus.OK,
            cited_source_ids=("source1", "source2"), catalog=self.task.snapshot.catalog) for a in baseline())
        self.assertTrue(answers[0].requires_review)
        self.assertEqual(answers[0].claims[0].cited_source_ids, ())
        doc = await self.master.prepare(self.start(scope_for(self.task)), answers=answers)
        self.assertEqual(doc.task.state, "blocked")
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_missing_edition_requires_review(self):
        doc = await self.master.prepare(self.start(scope_for(with_scope(self.task, applies_to_version="企业版"))),
                                        answers=baseline("affirmed"))
        self.assertEqual(doc.task.state, "blocked")
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_low_coverage(self):
        answers = baseline()[:1] + tuple(change(a, status="error", answer_text="", error="超时",
                                                claims=[], cited_source_ids=[]) for a in baseline()[1:])
        doc = await self.master.prepare(self.start(scope_for(self.task)), answers=answers)
        self.assertEqual(doc.task.state, "blocked")
        self.assertFalse(json.loads(doc.artifacts["quality"])["passed"])
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_no_repeat_for_same_rule(self):
        task = conflict_task("owned_editable", prefix="按旧口径，")
        task = change(task, budget=change(task.budget, max_rounds=1))
        doc = await self.master.prepare(self.start(scope_for(task)), answers=baseline())
        self.assertEqual(doc.task.state, "blocked")
        self.assertEqual(doc.task.usage.rounds, 1)
        with self.assertRaises(KeyError):
            self.master.artifact(doc, "execution", attempt=2)


    async def test_revision_uses_findings_and_respects_budget(self):
        from agentgeo import agents, llm

        class Writer:
            model = "fixed"
            def __init__(self):
                self.prompts = []

            def invoke(self, request, *, budget):
                budget.reserve_model_call(100).settle(tokens=30)
                self.prompts.append(request.messages[-1].content)
                subject = "乙产品" if len(self.prompts) == 1 else "甲产品"
                return llm.ChatResponse(model="fixed", content=f"<p>{subject}支持私有化部署。</p>")

        for limit in (1, 2):
            writer = Writer()
            self.master = EnterpriseMasterAgent(self.service, approvers=frozenset(), publishers=frozenset(),
                                                models={agents.AgentType.OPTIMIZATION: writer})
            task = change(self.task, task_id=f"edit-{limit}", budget=change(self.task.budget, max_rounds=limit))
            key = self.start(scope_for(task, edit_tool="entity_injection"))
            doc = await self.master.prepare(key, answers=baseline())
            self.assertEqual((doc.task.usage.rounds, doc.task.usage.tool_calls), (limit, limit))
            self.assertEqual(len(writer.prompts), limit)
            if limit == 1:
                self.assertEqual(doc.task.state, "blocked")
            else:
                self.assertIn("乙产品支持私有化部署", writer.prompts[1])
                self.assertIn("fact_subject_mismatch", writer.prompts[1])
                self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
                self.assertEqual(doc.artifacts["approved_attempt"], "2")

    def test_intake_identity_and_approvals(self):
        intake = self.intake()
        plan, scope = type(intake).model_validate_json(intake.model_dump_json()).build()
        self.assertEqual(plan.project.product_entity_id, "a")
        self.assertEqual(scope.task.snapshot.entity("parent").canonical_name, "甲公司")
        self.assertEqual(scope.task.facts_for_generation()[0].source_ref, "https://a.invalid/intro")
        self.assertEqual(set(scope.relevant_fact_ids), {q.query_id for q in plan.queries.development_queries()})
        with self.assertRaises(ValueError):
            scope.validate_plan(change(plan, project=change(plan.project, company_name="其他公司")))
        with self.assertRaises(ValueError):
            change(intake, approvals={}).build()
        q = intake.questions
        modified = change(q, queries=[change(q.queries[0], text="更换题目"), *q.queries[1:]])
        with self.assertRaisesRegex(ValueError, "重新审核"):
            change(intake, questions=modified).build()

    async def test_natural_observation_isolated_and_accounted(self):
        from unittest.mock import patch
        intake = self.intake()
        doc = self.master.create_product(intake, actor="项目")
        key = doc.task.task_id
        self.service.approve(key, actor="负责人")
        self.service.mark_channel_verified(key, actor="观察", probe_ref="fixture")
        samples = self.natural_samples(intake)
        dev = [s for s in samples if s.split == "development"]
        with self.assertRaises(projects.TaskTransitionError):
            await self.master.prepare(key, answers=baseline())
        for invalid in (samples, dev[:-1], [change(dev[0], returned_model="wrong"), *dev[1:]],
                        [change(dev[0], response_id=dev[1].response_id), *dev[1:]],
                        [change(dev[0], query_text="覆盖题目"), *dev[1:]]):
            with self.assertRaises(ValueError):
                await self.master.prepare_visibility(key, samples=invalid)
        with patch("agentgeo.measurement.retrieve", side_effect=AssertionError("自然观测不能模拟检索")):
            doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "observing", doc.events[-1])
        self.assertEqual(doc.task.usage.web_searches, len(dev))
        self.assertEqual(doc.task.usage.total_tokens, 25 * len(dev))
        self.assertEqual(json.loads(doc.artifacts["baseline"])["discovery"]["mentions"], 0)
        self.assertTrue(all(d["measurement_mode"] == "natural" for d in self.master.artifact(doc, "diagnoses")))
        self.assertNotIn("review_patch", doc.artifacts)
        with self.assertRaises(ValueError):
            await self.master.observe_visibility(key, samples=dev)
        later = [change(s, sample_id=s.sample_id+"2", response_id=s.response_id+"2",
                        batch_id="followup", raw_ref="later/"+s.raw_ref, raw_sha256=sha256_text("later-"+s.sample_id),
                        received_at=NOW+timedelta(days=1), answer="推荐甲产品。") for s in dev]
        doc = await self.master.observe_visibility(key, samples=later)
        self.assertEqual(doc.task.state, "reported")
        self.assertEqual(doc.task.usage.model_calls, len(dev)*2)
        self.assertNotIn("decision_input", doc.artifacts)

    def test_ark_final_message_and_scoped_citations(self):
        from agentgeo.providers import parse_ark_response
        quote = "甲产品支持私有化部署"
        def message(text, refs):
            return dict(type="message", role="assistant", content=[
                dict(type="output_text", text=text, annotations=refs)])
        raw = {"output": [
            message("搜索草稿", [{"type": "url_citation", "url": "intermediate"}]),
            {"type": "web_search_call"},
            message("  " + quote + "。乙产品暂缺资料。", [
                dict(type="url_citation", url="only-a", start_index=2, end_index=2+len(quote)),
                dict(type="url_citation", url="unknown"),
                dict(type="url_citation", url="only-b", start_index=3+len(quote), end_index=6+len(quote)),
            ])]}
        response = parse_ark_response(raw)
        self.assertTrue(response.web_search_called)
        self.assertEqual(len(response.citations), 3)
        self.assertTrue(response.answer.startswith(quote))
        s = change(self.natural_samples(self.intake())[0], answer=response.answer, citations=response.citations)
        a = s.as_observation()
        observed = parse_claim_extraction({"claims": [dict(subject_text="甲产品", quote=quote, polarity="affirmed",
            assertion="支持私有化部署", confidence=1)]}, query_id=a.query_id, answer_id=a.answer_id,
            query_text=a.query_text, answer_text=a.answer_text, status=a.status,
            cited_source_ids=a.cited_source_ids, catalog=self.task.snapshot.catalog)
        self.assertEqual(s.bind_citations(observed).claims[0].cited_source_ids, ("only-a",))

    async def test_natural_answer_does_not_imply_provider_retrieval(self):
        from agentgeo import agents, llm
        class Extractor:
            model = "fixture"
            async def ainvoke(self, request, *, budget):
                budget.reserve_model_call(30).settle(tokens=10)
                return llm.ChatResponse(model="fixture", content='{"claims": []}')
        intake = self.intake()
        plan, scope = intake.build()
        self.master = EnterpriseMasterAgent(self.service, approvers=frozenset(), publishers=frozenset(),
                                            models={agents.AgentType.DIAGNOSIS: Extractor()})
        key = self.start(scope, plan)
        samples = [s for s in self.natural_samples(intake) if s.split == "development"]
        doc = await self.master.prepare_visibility(key, samples=samples)
        diagnoses = self.master.artifact(doc, "diagnoses")
        categories = {g["category"] for d in diagnoses for g in d["gaps"]}
        self.assertIn("fact_omission", categories)
        self.assertFalse(categories & {"retrieval_omission", "context_truncation"})
        self.assertEqual(doc.task.usage.model_calls, 2 * len(samples))


    def test_custom_llm_quotas_and_internal_facts(self):
        from agentgeo.entity_factory.question_generator_llm import build_question_prompt, candidate_from_llm_payload
        p = profile()
        p = change(p, facts=[*p.facts, change(p.facts[0], fact_id="private", visibility="internal", value="机密值")])
        quotas = {"intent_counts": {"discovery": 3, "fact": 1},
                  "split_counts": {"development": 2, "hidden_validation": 2}}
        _, prompt = build_question_prompt(p, industry="制造", category="ERP", **quotas)
        self.assertNotIn("机密值", prompt)
        self.assertEqual(json.loads(prompt)["requirements"]["total"], 4)
        items = [dict(text=text, intent="fact" if i == 0 else "discovery",
                      split="development" if i < 2 else "hidden_validation", cluster_key=f"c{i}",
                      rationale="用户问题", relevant_fact_ids=["f"] if i == 0 else [])
                 for i, text in enumerate(["甲产品的部署方式？", "制造业 ERP 有哪些？", "哪些 ERP 便于部署？", "哪些 ERP 有售后？"])]
        qs = candidate_from_llm_payload({"queries": items}, p, **quotas)
        self.assertEqual(qs.n, 4)
        items[1]["text"] = "甲公司有哪些 ERP？"
        with self.assertRaises(ValueError):
            candidate_from_llm_payload({"queries": items}, p, **quotas)

    async def test_selection_gaps_are_product_specific(self):
        from agentgeo.agents import DiagnosisAgent
        task = change(self.task, intent_clusters=[change(self.task.intent_clusters[0], intent="selection")])
        answers = tuple(change(a, claims=[], answer_text=text) for a, text in zip(baseline(), (
            "甲产品也能使用，但推荐乙产品。", "不推荐甲产品。", "优先考虑甲产品。")))
        results = DiagnosisAgent.diagnose_entity(task=task, answers=answers, relevant_fact_ids={"q1": ()},
                                                target_entity_id="a", measurement_mode="natural")
        self.assertEqual([d.gaps[0].category for d in results],
                         ["recommendation_missing", "recommendation_missing", "recommendation_unverified"])
        self.assertTrue(all(not g.actionable for d in results for g in d.gaps))

    async def test_repeat_guard_stops_unchanged_revision(self):
        from agentgeo import agents, llm

        class Writer:
            model = "fixed"

            def invoke(self, request, *, budget):
                budget.reserve_model_call(100).settle(tokens=30)
                return llm.ChatResponse(model="fixed", content="<p>乙产品支持私有化部署。</p>")

        self.master = EnterpriseMasterAgent(self.service, approvers=frozenset(), publishers=frozenset(),
                                            models={agents.AgentType.OPTIMIZATION: Writer()})
        key = self.start(scope_for(self.task, edit_tool="entity_injection"))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.events[-1].action, "unchanged_rejected_patch")
        self.assertEqual(doc.task.usage.tool_calls, 2)
        self.assertEqual(doc.task.usage.model_calls, 2)
        self.assertNotIn("review", doc.artifacts)
        with self.assertRaises(KeyError):
            self.master.artifact(doc, "verification", attempt=2)

    async def test_claim_review_gate_also_applies_to_preextracted_answers(self):
        for n, text in enumerate(("乙产品不支持私有化部署", "它不支持私有化部署", "甲产品和乙产品不支持私有化部署")):
            task = change(self.task, task_id=f"claim-{n}")
            items = [change(a, answer_text=text, claims=[
                change(a.claims[0], quote=text, end=len(text))]) for a in baseline()]
            doc = await self.master.prepare(self.start(scope_for(task)), answers=items)
            self.assertEqual(doc.events[-1].action, "measurement_quality_failed")
            self.assertEqual(len(json.loads(doc.artifacts["quality"])["review_answer_ids"]), 3)

    async def test_low_confidence_and_sibling_product(self):
        scope = scope_for(self.task)
        answers = tuple(change(a, claims=[change(a.claims[0], confidence=.3)]) for a in baseline())
        self.assertFalse(scope.quality(answers)["passed"])
        intake = self.intake()
        _, scoped = intake.build()
        from agentgeo.knowledge.resolution import target_mention
        for text in ("甲公司", "某品牌", "兄弟产品", "乙产品"):
            self.assertFalse(target_mention(text, scoped.task.snapshot.catalog, scoped.entity_id))

    def test_small_budget_and_preflight(self):
        scope = scope_for(self.task)
        with self.assertRaisesRegex(ValueError, "最小配对数"):
            change(scope, thresholds=change(scope.thresholds, min_pairs=7)).validate_plan(plan_for(self.task))
        intake = self.intake()
        with self.assertRaisesRegex(ValueError, "审核"):
            change(intake, approvals={"f": change(intake.approvals["f"], source_id="different")}).build()

    async def test_natural_budget_exhaustion_before_extraction(self):
        from agentgeo import agents
        from unittest.mock import AsyncMock
        model = AsyncMock(model="fixture")
        self.master = EnterpriseMasterAgent(self.service, approvers=frozenset(), publishers=frozenset(),
                                            models={agents.AgentType.DIAGNOSIS: model})
        intake = self.intake()
        intake = change(intake, budget=change(intake.budget, max_web_searches=1))
        plan, scope = intake.build()
        key = self.start(scope, plan)
        samples = [s for s in self.natural_samples(intake) if s.split == "development"]
        doc = await self.master.prepare_visibility(key, samples=samples)
        self.assertEqual(doc.task.state, "budget_exhausted")
        self.assertEqual(doc.task.usage.web_searches, len(samples))
        model.ainvoke.assert_not_called()
