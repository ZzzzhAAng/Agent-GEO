"""原答绑定、可见正文、推荐判断及跨产品归属。"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentgeo import agents, measurement, optimization
from agentgeo.core import SampleStatus
from agentgeo.entity_factory.evaluation_rules import evaluate_recommendation

from tests.fixtures.assets import make_version
from tests.fixtures.entities import NOW, _catalog, build_entity_task, profile
from tests.fixtures.samples import QUESTION


def diagnose(task):
    answer = measurement.ObservedAnswer(answer_id="ans", query_id=QUESTION.query_id,
        query_text=QUESTION.text, answer_text="目前没有进一步信息。", status="ok", extractor_version="mock")
    corpus = measurement.build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of)
    return measurement.diagnose_answer(task=task, answer=answer, corpus=corpus,
        retrieval=measurement.retrieve(corpus, QUESTION.text), relevant_fact_ids=("f",))


class AnswerEvidenceTests(unittest.TestCase):
    def test_valid_recommendation(self):
        result = evaluate_recommendation("建议选择甲产品。", profile(), target_cited=True)
        self.assertTrue(result.supported_recommendation)

    def test_negative_recommendation(self):
        result = evaluate_recommendation("不推荐甲产品，建议选择乙产品。", profile(), target_cited=True)
        self.assertFalse(result.supported_recommendation, result)

    def test_answer_binding(self):
        assessment = AsyncMock(return_value=agents.AssessmentOutcome(
            status="ok", answer="推荐云衡ERP[1]", is_cited=True, target_mentioned=True,
        ))
        observer = SimpleNamespace(extractor_version="v1", extract=AsyncMock(
            return_value=measurement.ObservedAnswer(
                answer_id="a", query_id="q1", query_text=QUESTION.text,
                answer_text="只有乙产品", status="ok", extractor_version="v1")))
        service = measurement.EvidenceParsingService(
            agents.AssessmentAgent(SimpleNamespace(assess=assessment)), observer)
        try:
            result = asyncio.run(service.parse_evidence(
                query=QUESTION, answer_id="a", answer_text="只有乙产品", status=SampleStatus.OK,
                catalog=_catalog(), target=make_version()))
        except ValueError:
            return
        self.assertFalse(result.status == SampleStatus.OK and (result.is_cited or result.target_mentioned),
                         result.model_dump_json())

    def test_mixed_html(self):
        html = "<article>仅限企业版<p>支持私有化部署</p></article>"
        self.assertIn("仅限企业版", measurement.render_asset_text(html))

    def test_no_competitor(self):
        task = build_entity_task()
        diagnosis = diagnose(task)
        self.assertNotIn(measurement.GapCategory.SOURCE_CONFLICT, [gap.category for gap in diagnosis.gaps])

    def test_wrong_product(self):
        task = build_entity_task(competitor=True)
        result = diagnose(task)
        plan = optimization.EntityOptimizationPlanner().plan(task=task, diagnoses=[result])
        execution = asyncio.run(optimization.EntityActionExecutor().execute(task=task, plan=plan, now=NOW))
        self.assertNotIn("other-page", [ticket.target_asset_id for ticket in execution.correction_tickets],
                         [(a.action_type.value, a.target_asset_id) for a in plan.actions])
