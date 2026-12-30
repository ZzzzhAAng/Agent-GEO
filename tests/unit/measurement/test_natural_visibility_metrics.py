"""提及规则只匹配可见正文中的完整名称。"""
from __future__ import annotations

import unittest

from agentgeo.core import sha256_text
from agentgeo.knowledge.resolution import target_mention
from agentgeo.measurement.metrics.natural import NaturalMetrics
from agentgeo.measurement.retrieval.corpus import build_frozen_corpus
from agentgeo.measurement.retrieval.search import retrieve

from tests.fixtures.entities import EDITION, build_entity_task, change
from tests.fixtures.projects import ProductFixture


class MentionTests(unittest.TestCase):
    def test_complete_names_and_visible_text_only(self):
        catalog = build_entity_task().snapshot.catalog
        catalog = change(catalog, entities=[
            change(catalog.entities[0], canonical_name="云帆", aliases=[{"text": "GEO"}]),
            change(catalog.entities[1], canonical_name="云帆助手"),
        ])
        for text in ("云帆助手支持部署", "AgentGEO", "参见 https://geo.example.com/云帆"):
            self.assertIs(target_mention(text, catalog, "a"), False)
        self.assertIs(target_mention("选 GEO 系统", catalog, "a"), True)


class NaturalMetricTests(ProductFixture, unittest.TestCase):
    def test_formal_measurement_uses_catalog_for_product_version_and_siblings(self):
        intake = change(self.intake(), versions=[EDITION])
        plan, scope = intake.build()
        scorer = NaturalMetrics(
            task=scope.task, entity_id=scope.entity_id, measurement_mode="natural", sampling=scope.sampling,
            min_valid_rate=scope.min_valid_rate, min_decidable_rate=scope.min_decidable_rate,
            min_valid_per_query=scope.min_valid_per_query,
        )
        samples = [s for s in self.natural_samples(intake) if s.split == "development"]
        for text, expected in (("甲产品企业版可用。", 1), ("甲公司提供支持。", 0),
                               ("兄弟产品企业版可用。", 0), ("企业版可用。", None)):
            with self.subTest(answer=text):
                answers = tuple(change(s, answer=text).as_observation() for s in samples)
                result = scorer.quality(answers, plan.metrics)
                self.assertEqual(result, scope.quality(answers, plan.metrics))
                metric = result["metrics"]["target_mention"]
                self.assertEqual(metric["value"], expected)
                self.assertEqual(result["passed"], expected is not None)
                if expected is None:
                    self.assertEqual(metric["denominator"], 0)
                    self.assertTrue(metric["review_answer_ids"])

    def test_frozen_corpus_and_rankings_match_pre_migration(self):
        task = self.task
        corpus = build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of)
        result = retrieve(corpus, "甲产品")
        self.assertEqual(sha256_text(corpus.model_dump_json(round_trip=True)),
                         "b120ef39e4cfcf2f831dc87a36260c238391eab6446de1c5dccbf3fdc899894c")
        self.assertEqual(sha256_text(result.model_dump_json(round_trip=True)),
                         "5c93d5222f4058ef82bda34d3497bd02bbd38a27bae3e9748b91306a383ef7f1")
