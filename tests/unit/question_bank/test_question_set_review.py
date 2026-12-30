"""校验历史问集、规则与模型出题的审核边界。"""
import json
import unittest
from pathlib import Path

from agentgeo.knowledge.profile import EntityProfile
from agentgeo.question_bank.generator import generate_question_set
from agentgeo.question_bank.review import apply_review_decisions, create_review_queue, require_reviewed_questions
from agentgeo.question_bank.validation import CandidateValidationError, validate_llm_queries, validate_quotas

from tests.fixtures.entities import NOW, change, profile
from tests.fixtures.samples import questions


class QuestionBankTests(unittest.TestCase):
    def test_profile_schema_and_old_path_are_compatible(self):
        package = Path(__file__).resolve().parents[3] / "agentgeo"
        schema = package / "knowledge" / "entity_profile_schema.json"
        old = package / "entity_factory" / schema.name
        self.assertEqual(old.read_bytes(), schema.read_bytes())
        self.assertEqual(json.loads(schema.read_text(encoding="utf-8")), {
            **EntityProfile.model_json_schema(), "$schema": "https://json-schema.org/draft/2020-12/schema",
        })

    def test_review_preserves_pre_migration_digests(self):
        data = profile()
        draft = generate_question_set(data, industry="制造", category="ERP")
        queue = create_review_queue(draft)
        queue.update(reviewer="审核", reviewed_at=NOW.isoformat())
        for item in queue["items"]:
            item["review_decision"] = "approve"
        approved = apply_review_decisions(draft, queue, data)
        # R07 验收时用相同档案与审核决定生成的摘要。
        self.assertEqual(approved.checks["profile_digest"],
                         "a3ff090d0b6ddeb22c928937f9fd370bc141b415e4acd2b8fbbae5c7a93a2c48")
        self.assertEqual(approved.checks["questions_digest"],
                         "c00316c61d34add115dd9690cf25a86f56241b086ac9d475876afdb8a03089c3")
        require_reviewed_questions(approved, data)
        with self.assertRaisesRegex(ValueError, "重新审核"):
            require_reviewed_questions(approved, change(data, company="另一家公司"))

    def test_validation_is_independent_of_the_model(self):
        with self.assertRaises(ValueError):
            validate_quotas({"discovery": 3}, {"development": 1, "hidden_validation": 1})
        data = profile()
        rows = questions()
        self.assertEqual(len(validate_llm_queries(rows, data)), 18)
        for index, update in (
            (0, {"text": "甲产品值得推荐吗？"}),
            (8, {"relevant_fact_ids": ["missing"]}),
            (12, {"cluster_key": rows["queries"][8]["cluster_key"]}),
        ):
            changed = list(rows["queries"])
            changed[index] = {**changed[index], **update}
            with self.subTest(update=update), self.assertRaises(CandidateValidationError):
                validate_llm_queries({"queries": changed}, data)
