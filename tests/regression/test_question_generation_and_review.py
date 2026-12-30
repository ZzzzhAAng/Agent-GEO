"""问集生成重试、渠道、批准依据、分簇与审核时效。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import Mock

from agentgeo import llm
from agentgeo.entity_factory.contracts import EntityProfile
from agentgeo.entity_factory.question_generator_llm import (
    candidate_from_llm_payload, generate_question_set_with_llm,
)
from agentgeo.entity_factory.question_review import apply_review_decisions, create_review_queue

from tests.fixtures.entities import NOW, profile
from tests.fixtures.samples import questions


class QuestionReviewTests(unittest.TestCase):
    def test_platform_roundtrip(self):
        fake = Mock()
        fake.invoke.return_value = llm.ChatResponse(model="fake", content=json.dumps(questions()))
        chosen = ("测试渠道一", "测试渠道二")
        result = generate_question_set_with_llm(profile(), fake, target_platforms=chosen)
        self.assertEqual(result.candidate.target_platforms, chosen)

    def test_empty_response_retry(self):
        model = Mock()
        model.invoke.side_effect = [
            llm.ChatResponse(model="fake", content=""),
            llm.ChatResponse(model="fake", content=json.dumps(questions())),
        ]
        try:
            result = generate_question_set_with_llm(profile(), model, max_attempts=2)
        except ValueError as exc:
            self.fail(f"实际调用 {model.invoke.call_count} 次后终止，{exc}")
        self.assertEqual(len(result.attempts), 2)

    def test_rejected_fact_in_prompt(self):
        from agentgeo.entity_factory.question_generator_llm import build_question_prompt
        data = profile().model_dump(mode="json")
        data["facts"].append(dict(fact_id="old", attribute="旧口径", value="旧值",
                                  source_ids=["src"], review_status="rejected"))
        source = EntityProfile.model_validate(data)
        try:
            _, user_prompt = build_question_prompt(source)
        except ValueError:
            return
        self.assertNotIn("old", [item["fact_id"] for item in json.loads(user_prompt)["facts"]])

    def test_cluster_split(self):
        from agentgeo.entity_factory import generate_question_set
        candidate = generate_question_set(profile(), industry="制造", category="ERP")
        splits = {}
        for q in candidate.queries:
            theme = q.cluster_id.removesuffix("_" + q.split)
            splits.setdefault(theme, set()).add(q.split)
        leaks = sorted(theme for theme in splits if len(splits[theme])>1)
        self.assertFalse(leaks and not candidate.checks["cross_split_cluster_leaks"], leaks)

    def test_stale_question_review(self):
        a = candidate_from_llm_payload(questions(), profile())
        b = candidate_from_llm_payload(questions("适合小企业的财务软件有哪些？"), profile())
        queue = create_review_queue(a)
        queue.update(reviewer="测试审核人", reviewed_at=NOW.isoformat())
        for item in queue["items"]:
            item["review_decision"] = "approve"
        self.assertEqual(apply_review_decisions(a, queue, profile()).status, "approved_by_human_review")
        with self.assertRaises(ValueError, msg="旧队列不应批准另一批正文"):
            apply_review_decisions(b, queue, profile())
