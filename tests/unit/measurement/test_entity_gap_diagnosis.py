"""产品、事实、检索三类缺口的独立边界和历史凭据。"""
import unittest
from unittest.mock import patch

from agentgeo import measurement
from agentgeo.knowledge import IntentType
from agentgeo.measurement.diagnosis import contracts, gaps
from agentgeo.measurement.diagnosis.product_gaps import product_gaps

from tests.fixtures.assets import replace_text, with_assets
from tests.fixtures.entities import build_entity_task, change, conflict_task
from tests.fixtures.samples import baseline


class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.task = build_entity_task()
        self.positive = with_assets(
            self.task, replace_text(self.task.snapshot.assets[0], "<p>甲产品支持私有化部署。</p>"),
        )
        self.answer = change(baseline()[0], claims=(), answer_text="暂无更多信息。")

    def diagnose(self, task, *, intent="discovery", answer=None, mode="sandbox", limit=900, missed=False):
        task = change(task, intent_clusters=[change(task.intent_clusters[0], intent=intent)])
        answer = answer or self.answer
        corpus = measurement.build_frozen_corpus(
            snapshot=task.snapshot, as_of=task.as_of, config=measurement.RetrievalConfig(max_context_chars=limit),
        )
        retrieval = measurement.retrieve(corpus, answer.query_text) if mode == "sandbox" else None
        if missed:
            retrieval = change(retrieval, hits=(), context_text="")
        return measurement.diagnose_answer(
            task=task, answer=answer, corpus=corpus, retrieval=retrieval, relevant_fact_ids=("f",),
            target_entity_id="a", measurement_mode=mode,
        )

    def test_visible_evidence_distinguishes_fact_and_scenario(self):
        fact, = self.diagnose(self.positive, intent="fact").gaps
        self.assertEqual(fact.category, "fact_omission")
        self.assertTrue(fact.actionable)
        self.assertEqual(fact.gap_id, "gap-4a1a107cce1edab1")
        self.assertEqual([e.kind for e in fact.evidence],
                         ["authoritative_fact", "retrieved_snippet", "asset_chunk"])
        scenario = self.diagnose(self.positive).gaps[-1]
        self.assertEqual(scenario.category, "scenario_difference")
        self.assertFalse(scenario.actionable)
        self.assertTrue(scenario.requires_human_review)

    def test_no_evidence_miss_and_truncation_are_distinct(self):
        self.assertEqual(self.diagnose(self.task).gaps[-1].category, "unknown")
        missed = self.diagnose(self.positive, missed=True).gaps[-1]
        self.assertEqual(missed.category, "retrieval_omission")
        self.assertEqual(missed.gap_id, "gap-3044d9e465eb0d90")
        truncated = self.diagnose(self.positive, limit=2).gaps[-1]
        self.assertEqual(truncated.category, "context_truncation")
        self.assertEqual(truncated.gap_id, "gap-8a6d113ad7e30d3e")
        self.assertEqual(truncated.evidence[1].excerpt, "甲产")

    def test_natural_omission_never_attributes_retrieval(self):
        with patch("agentgeo.measurement.diagnosis.fact_gaps.retrieval_gap") as sandbox:
            result = self.diagnose(self.positive, mode="natural", intent="fact")
            sandbox.assert_not_called()
        gap, = result.gaps
        self.assertEqual(gap.gap_id, "gap-cd2c2977dcd97f3d")
        self.assertFalse(gap.actionable)
        self.assertEqual([e.kind for e in gap.evidence], ["authoritative_fact"])
        self.assertEqual(result.status, "needs_review")

    def test_conflicting_source_and_answer_keep_separate_evidence(self):
        result = self.diagnose(conflict_task("external_read_only"), answer=baseline()[0])
        source, claim = result.gaps
        self.assertEqual((source.category, claim.category), ("source_conflict", "fact_error"))
        self.assertEqual(result.actionable_gap_ids, (source.gap_id,))
        self.assertEqual([source.gap_id, claim.gap_id], ["gap-f8fa2a1a09183b9d", "gap-b76526f5729a32d6"])

    def test_product_recommendation_and_competitor_are_review_only(self):
        for text, expected in (
            ("推荐甲产品", ["recommendation_unverified"]),
            ("甲产品", ["recommendation_missing"]),
            ("乙产品", ["product_not_mentioned", "competitor_difference"]),
        ):
            findings = product_gaps(self.task, change(self.answer, answer_text=text), "a", IntentType.SELECTION)
            self.assertEqual([g.category for g in findings], expected)
            self.assertTrue(all(g.requires_human_review and not g.actionable for g in findings))

    def test_low_confidence_and_failed_samples_cannot_authorize_changes(self):
        answer = baseline()[0]
        weak = change(answer, claims=[change(answer.claims[0], confidence=0.2)])
        self.assertEqual([g.category for g in self.diagnose(self.positive, answer=weak).gaps], ["claim_review"])
        failed = change(self.answer, status="error", error="timeout", answer_text="")
        result = self.diagnose(self.positive, answer=failed)
        self.assertEqual((result.status, result.gaps), ("measurement_failed", ()))
        self.assertIs(gaps.DiagnosisResult, contracts.DiagnosisResult)
        self.assertIs(measurement.EntityGap, contracts.EntityGap)
