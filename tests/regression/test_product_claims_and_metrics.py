"""产品版本归属、断言复核和自然观测指标分母。"""
from __future__ import annotations

import json
import unittest

from agentgeo.knowledge.resolution import assertion_subjects, target_mention
from agentgeo.measurement.evidence.claim_checks import check_target_claims
from agentgeo.measurement.observation import parse_claim_extraction

from tests.fixtures.entities import EDITION, build_entity_task, change
from tests.fixtures.models import Extractor
from tests.fixtures.projects import ProductFixture, measure_facts
from tests.fixtures.samples import baseline, claim, later


class ProductClaimTests(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def test_extracted_quote_cannot_drop_a_retraction_from_the_original_answer(self):
        answer = baseline("affirmed")[0]
        for suffix in ("，但仅限企业版。", "的说法不正确。"):
            with self.subTest(suffix=suffix):
                row = change(answer, answer_text=answer.answer_text + suffix)
                check, = check_target_claims(row, self.task.snapshot.catalog, "a", self.task.facts_for_generation())
                self.assertEqual(check.verdict, "review")

    def test_numeric_claims_bind_equivalent_decimals_but_require_the_approved_unit(self):
        task = build_entity_task(unit=True)
        answer = baseline("affirmed")[0]
        for value, expected in (("30.0 天", "support"), ("30周", "review"), ("130天", "review")):
            with self.subTest(value=value):
                quote = f"甲产品服务期限为{value}"
                item = change(answer.claims[0], assertion=value, attribute="服务期限", quote=quote, end=len(quote))
                row = change(answer, answer_text=quote, claims=[item])
                check, = check_target_claims(row, task.snapshot.catalog, "a", task.facts_for_generation())
                self.assertEqual(check.verdict, expected)

    async def test_edition_counts_for_product_but_generic_name_is_ambiguous(self):
        i = change(self.intake(), versions=[EDITION])
        catalog = i.snapshot().catalog
        self.assertIsNone(target_mention("推荐企业版。", catalog, "a"))
        self.assertIs(target_mention("推荐乙产品企业版。", catalog, "a"), False)
        self.assertIs(target_mention("甲公司旗下的兄弟产品", catalog, "a"), False)
        self.assertEqual(assertion_subjects("甲产品企业版支持私有化部署", catalog), {"a"})
        key, dev = self.start_observation(i, answer="建议选择甲产品企业版。")
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(json.loads(doc.artifacts["baseline"])["discovery"]["mentions"], 2)
        self.assertNotIn("product_not_mentioned", [g["category"] for d in self.master.artifact(doc, "diagnoses")
                                                   for g in d["gaps"]])
        self.assertEqual(json.loads(doc.artifacts["quality"])["metrics"]["target_mention"]["value"], 1)

    def test_shared_edition_never_resolves_to_one_product(self):
        catalog = change(self.intake(), versions=[EDITION]).snapshot().catalog
        other = change(catalog.relations[2], relation_id="other", source_id="other")
        shared = change(catalog, relations=[*catalog.relations, other])
        self.assertIsNone(target_mention("推荐甲产品企业版", shared, "a"))

    def test_version_subject_resolves_without_losing_scope(self):
        i = change(self.intake(), versions=[EDITION])
        item = claim("甲产品企业版")
        answer = parse_claim_extraction({"claims": [item]}, answer_id="r", query_id="q", query_text="部署？",
                                        answer_text=item["quote"], status="ok", catalog=i.snapshot().catalog)
        self.assertFalse(answer.requires_review)
        self.assertEqual((answer.claims[0].subject_entity_id, answer.claims[0].version_entity_id), ("a", "ed"))

    async def test_unsolicited_denial_checked_in_all_four_intents(self):
        item = claim()
        key, dev = self.start_observation(self.intake(), model=Extractor(item), answer=item["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual({s.intent.value for s in dev}, {"fact", "discovery", "selection", "comparison"})
        for d in self.master.artifact(doc, "diagnoses"):
            self.assertEqual([g["fact_ids"] for g in d["gaps"] if g["category"] == "fact_error"], [["f"]])

    async def test_unrelated_unknown_claim_does_not_hide_a_product_error(self):
        target, unknown = claim(), claim("新竞品", negative=False)
        key, dev = self.start_observation(self.intake(), model=Extractor(target, unknown),
                              answer=target["quote"]+"。"+unknown["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "observing")
        self.assertTrue(json.loads(doc.artifacts["quality"])["passed"])
        self.assertIn("fact_error", [g["category"] for g in self.master.artifact(doc, "diagnoses")[0]["gaps"]])

    async def test_competitor_denial_is_not_a_target_error_or_a_required_fact(self):
        item = claim("乙产品")
        key, dev = self.start_observation(self.intake(), model=Extractor(item), answer=item["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        for d in self.master.artifact(doc, "diagnoses"):
            categories = {g["category"] for g in d["gaps"]}
            self.assertNotIn("fact_error", categories)
            self.assertEqual("fact_omission" in categories, d["query_id"].startswith("factory_fact"))

    async def test_required_metrics_without_denominator_block_baseline(self):
        for protection in (False, True):
            i = measure_facts(change(self.intake(), task_id=f"facts-{protection}"), protection=protection)
            key, dev = self.start_observation(i, model=Extractor())
            doc = await self.master.prepare_visibility(key, samples=dev)
            self.assertEqual(doc.task.state, "blocked")
            score = json.loads(doc.artifacts["quality"])["metrics"]["fact_error_rate"]
            self.assertEqual((score["status"], score["denominator"], score["value"]), ("insufficient_data", 0, None))
            self.assertNotIn("natural_metrics", doc.artifacts)

    async def test_fact_metric_and_mention_use_independent_counts(self):
        i = measure_facts(self.intake(), protection=True)
        denial = claim()
        model = Extractor(denial)
        key, dev = self.start_observation(i, model=model, answer=denial["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "observing")
        model.claims = [claim(negative=False)]
        obs = await self.master.observe_visibility(key, samples=[change(s, answer=model.claims[0]["quote"])
                                                                for s in later(dev)])
        self.assertEqual(obs.task.state, "reported")
        metrics = json.loads(obs.artifacts["natural_metrics"])
        self.assertEqual(metrics["baseline"]["fact_error_rate"]["value"], 1)
        self.assertEqual(metrics["followup"]["fact_error_rate"]["value"], 0)
        self.assertEqual(metrics["baseline"]["fact_error_rate"]["denominator"], 1)
        self.assertEqual(metrics["baseline"]["target_mention"]["denominator"], 2)

    async def test_followup_with_unresolved_claim_cannot_complete(self):
        item = claim()
        model = Extractor(item)
        key, dev = self.start_observation(measure_facts(self.intake()), model=model, answer=item["quote"])
        await self.master.prepare_visibility(key, samples=dev)
        model.claims = [claim(confidence=.2)]
        doc = await self.master.observe_visibility(key, samples=later(dev))
        self.assertEqual(doc.task.state, "blocked")
        score = json.loads(doc.artifacts["followup_quality"])["metrics"]["fact_error_rate"]
        self.assertEqual(score["status"], "requires_review")
        self.assertNotIn("natural_metrics", doc.artifacts)

    async def test_duplicate_extraction_cannot_inflate_denominator(self):
        item = claim()
        key, dev = self.start_observation(measure_facts(self.intake()), model=Extractor(item, item), answer=item["quote"])
        doc = await self.master.prepare_visibility(key, samples=dev)
        score = json.loads(doc.artifacts["quality"])["metrics"]["fact_error_rate"]
        self.assertEqual((score["numerator"], score["denominator"]), (1, 1))

    async def test_version_scope_not_promoted_to_product_wide_fact(self):
        i = measure_facts(self.intake())
        a = change(i.approvals["f"], applies_to_version="企业版",
                   evidence=dict(quote="甲产品企业版支持私有化部署", locator="白皮书"))
        i = change(i, versions=[EDITION], approvals={**i.approvals, "f": a})
        for index, name in enumerate(("甲产品", "甲产品企业版")):
            item = claim(name)
            key, dev = self.start_observation(change(i, task_id=f"edition-{index}"), model=Extractor(item), answer=item["quote"])
            doc = await self.master.prepare_visibility(key, samples=dev)
            score = json.loads(doc.artifacts["quality"])["metrics"]["fact_error_rate"]
            self.assertEqual(score["status"], "requires_review" if index == 0 else "evaluated")
            self.assertEqual(score["denominator"], index)

    def test_fact_metric_requires_frozen_extractor(self):
        i = measure_facts(self.intake())
        with self.assertRaisesRegex(ValueError, "抽取模型"):
            change(i, sampling=change(i.sampling, extractor_model=None)).build()

    async def test_unsupported_judges_rejected_before_sampling(self):
        i = self.intake()
        for name, intent in (("supported_recommendation", "selection"), ("comparison_accuracy", "comparison")):
            spec = change(i.metrics.primary_metric, metric_id=name, intent_scope=[intent])
            for metrics in (change(i.metrics, primary_metric=spec), change(i.metrics, protection_metrics=[spec])):
                with self.assertRaisesRegex(ValueError, name):
                    change(i, metrics=metrics).build()
        key, dev = self.start_observation(change(i, metrics=change(i.metrics, secondary_metrics=[spec])))
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(json.loads(doc.artifacts["quality"])["metrics"][name]["status"], "unsupported")
