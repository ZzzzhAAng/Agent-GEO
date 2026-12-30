"""候选核验、复测配对可比性和采纳条件。"""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentgeo import agents, llm, measurement, optimization
from agentgeo.core import SourceAssignment

from tests.fixtures.entities import NOW, build_entity_task
from tests.fixtures.projects import TEST_BUDGET, action_plan
from tests.fixtures.samples import make_sample


def build_candidate(task):
    plan = action_plan(task)
    execution = asyncio.run(optimization.EntityActionExecutor().execute(task=task, plan=plan, now=NOW))
    verification = asyncio.run(optimization.EntityGroupVerifier().verify(task=task, execution=execution))
    return execution, verification


class RetestDecisionTests(unittest.TestCase):
    def test_valid_pair(self):
        result = measurement.paired_comparison(
            [measurement.SampleObservation("page", 1, make_sample())],
            [measurement.SampleObservation("page", 1, make_sample(
                group_id="B", request_id="req-002", cited_labels=()))],
            left_label="A", right_label="B", pages=["page"], queries=["q1"],
            repeats=1, metric=measurement.citation_metric("yunheng"))
        self.assertEqual((result["common_valid_pairs"], result["difference_pp"]), (1, 100.0))

    def test_noncomparable_pairs(self):
        for key, value in [
            ("query_version", "qset-2"), ("model_version", "another-model"),
            ("prompt_version", "new-prompt"),
            ("source_map", (SourceAssignment(label="S1", document_id="yunheng"),
                            SourceAssignment(label="S2", document_id="zhizao"))),
        ]:
            with self.subTest(field=key):
                left = make_sample()
                right = make_sample(group_id="B", request_id="req-002", cited_labels=("S1",)
                                    if key == "source_map" else (), **{key:value})
                try:
                    result = measurement.paired_comparison(
                        [measurement.SampleObservation("page", 1, left)],
                        [measurement.SampleObservation("page", 1, right)],
                        left_label="A", right_label="B", pages=["page"], queries=["q1"],
                        repeats=1, metric=measurement.citation_metric("yunheng"))
                except measurement.MeasurementDataError:
                    continue
                self.assertEqual(result["common_valid_pairs"], 0, result)

    def test_unit_preserved(self):
        task = build_entity_task(unit=True)
        execution, verification = build_candidate(task)
        html = execution.candidate_snapshot.asset("product").active_version.content
        self.assertTrue("30天" in html.replace(" ", "") or verification.approval is None,
                        f"{html} 核验结果 {verification.status.value}")

    def test_retest_model_change(self):
        task = build_entity_task()
        execution, verification = build_candidate(task)
        self.assertIsNotNone(verification.approval, verification.findings)

        class Answerer:
            async def answer(self, *, retrieval, **kwargs):
                new = "已核实信息" in retrieval.context_text
                return measurement.GeneratedAnswer(
                    answer="甲产品" if new else "乙产品", status="ok",
                    model_version="model-v2" if new else "model-v1")

        run = optimization.EntityRetestRunner(answerer=Answerer(),
            judge=optimization.RuleBasedRetestJudge(target_aliases=("甲产品",)))
        result = asyncio.run(run.run(task=task, execution=execution, approval=verification.approval))
        self.assertEqual(result.model_versions, ("model-v1", "model-v2"))
        self.assertNotEqual(result.comparisons[0].decision, "improved", result.comparisons[0])

    def test_error_rate_direction(self):
        # 对于越低越好的错误率，20 个配对中有 4 个从正确变成错误。
        data = agents.DecisionInput(
            decision_id="d", baseline_metrics={"fact_error_rate": 0.1},
            candidate_metrics={"fact_error_rate": 0.3},
            verification_results=[dict(query_id="q1", status="pass")],
            comparison_analysis=dict(metric="fact_error_rate", n_pairs=20, mean_delta_pp=20,
                ci95_low_pp=5, ci95_high_pp=40, evidence_status="sufficient"))
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=llm.ChatResponse(model="fake",
            content=json.dumps(dict(action="adopt", reason="差值大于零", next_steps=["保留"])))))
        from agentgeo.agents.base import AgentOutputError
        try:
            result = asyncio.run(agents.DecisionAgent(model, llm.BudgetTracker(TEST_BUDGET)).decide(data))
        except (AgentOutputError, ValueError):
            return
        self.assertNotEqual(result.action, "adopt")

    def test_nonfinite_adoption(self):
        from agentgeo.agents.base import AgentOutputError
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=llm.ChatResponse(model="fake",
            content=json.dumps(dict(action="adopt", reason="采纳", next_steps=["保留"])))))
        try:
            data = agents.DecisionInput(
                decision_id="d", verification_results=[dict(query_id="q1", status="pass")],
                comparison_analysis=dict(metric="target_mention", n_pairs=25,
                    mean_delta_pp=float("nan"), ci95_low_pp=float("nan"), ci95_high_pp=float("nan")))
            result = asyncio.run(agents.DecisionAgent(model, llm.BudgetTracker(TEST_BUDGET)).decide(data))
        except (AgentOutputError, ValueError):
            return
        self.assertNotEqual(result.action, "adopt")
