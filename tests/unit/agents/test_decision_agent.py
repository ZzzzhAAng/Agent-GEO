"""决策的采纳门槛、失败归因与任务图路由。"""
from __future__ import annotations

import asyncio
import json
import unittest

from agentgeo import agents, llm
from agentgeo.agents import (
    AgentTask,
    AgentType,
    ComparisonAnalysis,
    DecisionAgent,
    DecisionInput,
    DecisionResult,
    DecisionThresholds,
    DecisionVerificationResult,
    FailureAttribution,
    SimpleTaskExecutor,
    TaskStatus,
)
from agentgeo.agents.base import AgentOutputError
from agentgeo.core import BudgetLimits, TokenUsage
from agentgeo.llm import BudgetTracker, ChatResponse

from tests.fixtures.entities import build_entity_task


def budget(max_model_calls: int = 20) -> BudgetTracker:
    return BudgetTracker(
        BudgetLimits(
            max_rounds=3,
            max_tool_calls=6,
            max_model_calls=max_model_calls,
            max_tokens=100_000,
        )
    )


class RecordingJSONModel:
    model = "decision-fake"

    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    async def ainvoke(self, request, *, budget=None):
        self.requests.append(request)
        return ChatResponse(
            content=json.dumps(self.payload, ensure_ascii=False),
            model=self.model,
            finish_reason="stop",
            usage=TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            attempts=1,
        )


def regression_input(*, pairs: int = 8, losses: int = 2) -> DecisionInput:
    """候选覆盖下降且置信区间包含零。"""
    covered = pairs // 2
    return DecisionInput(
        decision_id="coverage-regression",
        baseline_metrics={"relevant_fact_value_covered": covered / pairs},
        candidate_metrics={"relevant_fact_value_covered": (covered - losses) / pairs},
        verification_results=(),
        business_thresholds=DecisionThresholds(
            min_improvement_pp=0, require_ci_excludes_zero=True, min_pairs=pairs, max_regressed_queries=0,
        ),
        comparison_analysis=ComparisonAnalysis(
            baseline_name="original",
            candidate_name="edited",
            metric="relevant_fact_value_covered",
            n_pairs=pairs,
            mean_delta_pp=-100 * losses / pairs,
            ci95_low_pp=-100,
            ci95_high_pp=0,
            regressed_query_ids=tuple(f"lost-{i}" for i in range(losses)),
            evidence_status="insufficient",
        ),
        candidate_cost_cny=0,
        failure_attribution=(),
    )


def positive_input() -> DecisionInput:
    """满足覆盖率和费用门槛的候选。"""
    return DecisionInput(
        decision_id="coverage-gain-adopt",
        baseline_metrics={"relevant_fact_value_covered": 4 / 9},
        candidate_metrics={"relevant_fact_value_covered": 5 / 9},
        verification_results=(
            DecisionVerificationResult(query_id="improved", status="pass"),
        ),
        business_thresholds=DecisionThresholds(
            min_improvement_pp=0.0,
            max_cost_cny=0.0,
            require_ci_excludes_zero=True,
            min_pairs=9,
            max_regressed_queries=0,
        ),
        comparison_analysis=ComparisonAnalysis(
            baseline_name="original",
            candidate_name="edited",
            metric="relevant_fact_value_covered",
            n_pairs=9,
            mean_delta_pp=11.11,
            ci95_low_pp=0.01,
            ci95_high_pp=22.2,
            improved_query_ids=("improved",),
            regressed_query_ids=(),
            evidence_status="sufficient",
        ),
        candidate_cost_cny=0.0,
        failure_attribution=(),
    )


def adopt_payload() -> dict:
    return {
        "action": "adopt",
        "reason": "覆盖率提高，置信区间排除零，成本符合要求，核验通过。",
        "next_steps": ["在下一轮同条件下复测，保留配对样本。"],
        "risk_flags": ["结果仅基于开发集，不能外推。"],
    }


def rollback_payload() -> dict:
    return {
        "action": "rollback",
        "reason": "覆盖率下降，置信区间包含零，证据不足。",
        "next_steps": ["恢复原稿，使用独立问题复测。"],
        "risk_flags": ["配对样本有限。"],
    }


class DecisionAgentTests(unittest.TestCase):
    def test_comparison_labels_default_to_roles_and_preserve_explicit_names(self):
        data = dict(metric="target_mention", n_pairs=1, mean_delta_pp=0)
        default = ComparisonAnalysis(**data)
        self.assertEqual((default.baseline_name, default.candidate_name), ("baseline", "candidate"))
        custom = ComparisonAnalysis(**data, baseline_name="previous", candidate_name="revised")
        self.assertEqual(ComparisonAnalysis.model_validate_json(custom.model_dump_json()), custom)

    def decide(self, decision_input: DecisionInput, payload: dict):
        model = RecordingJSONModel(payload)
        agent = DecisionAgent(model, budget())
        result = asyncio.run(agent.decide(decision_input))
        return result, model

    def test_declining_coverage_and_inconclusive_interval_block_adoption(self):
        for pairs, losses in ((8, 2), (10, 1)):
            with self.subTest(pairs=pairs, losses=losses):
                data = regression_input(pairs=pairs, losses=losses)
                result, model = self.decide(data, rollback_payload())
                self.assertEqual(result.action, "rollback")
                prompt = model.requests[0].messages[-1].content
                self.assertIn(f"mean_delta_pp={data.comparison_analysis.mean_delta_pp:g}", prompt)
                self.assertIn('"evidence_status": "insufficient"', prompt)
                self.assertIn("包含 0", prompt)
                with self.assertRaises(AgentOutputError):
                    self.decide(data, adopt_payload())

    def test_coverage_gain_with_zero_cost_can_adopt(self):
        result, _ = self.decide(positive_input(), adopt_payload())
        self.assertEqual(result.action, "adopt")
        self.assertTrue(result.next_steps)

        costly = positive_input().model_copy(update={"candidate_cost_cny": 1.5})
        with self.assertRaises(AgentOutputError):
            self.decide(costly, adopt_payload())

    def test_answerer_majority_attribution_suggests_refine(self):
        data = positive_input().model_copy(
            update={
                "failure_attribution": (
                    FailureAttribution(
                        category="answerer_selection_failure", count=4
                    ),
                    FailureAttribution(category="content_strategy_gap", count=1),
                )
            }
        )
        refine = {
            "action": "refine",
            "reason": "5 个失败中 4 个（80%）是回答器选句失败，不是内容策略效果；先修回答器再判断。",
            "next_steps": ["更换回答器后重新比较原稿与候选。"],
            "risk_flags": ["不能把回答器选句结果归因于内容策略。"],
        }
        result, model = self.decide(data, refine)
        self.assertEqual(result.action, "refine")
        self.assertIn("answerer_selection_failure=4/5", model.requests[0].messages[-1].content)
        with self.assertRaises(AgentOutputError):
            self.decide(data, adopt_payload())

    def test_verification_reject_blocks_adopt(self):
        data = positive_input().model_copy(
            update={
                "verification_results": (
                    DecisionVerificationResult(
                        query_id="improved",
                        status="reject",
                        reasons=("候选新增了未经批准的断言",),
                    ),
                )
            }
        )
        with self.assertRaises(AgentOutputError):
            self.decide(data, adopt_payload())
        result, _ = self.decide(data, rollback_payload())
        self.assertEqual(result.action, "rollback")

    def test_ci_zero_and_insufficient_evidence_block_adopt(self):
        includes_zero = positive_input().model_copy(
            update={
                "comparison_analysis": ComparisonAnalysis(
                    metric="relevant_fact_value_covered",
                    n_pairs=9,
                    mean_delta_pp=11.11,
                    ci95_low_pp=-1.0,
                    ci95_high_pp=22.2,
                    evidence_status="sufficient",
                )
            }
        )
        with self.assertRaises(AgentOutputError):
            self.decide(includes_zero, adopt_payload())

        insufficient = positive_input().model_copy(
            update={
                "comparison_analysis": ComparisonAnalysis(
                    metric="relevant_fact_value_covered",
                    n_pairs=9,
                    mean_delta_pp=11.11,
                    ci95_low_pp=0.01,
                    ci95_high_pp=22.2,
                    evidence_status="insufficient",
                )
            }
        )
        with self.assertRaises(AgentOutputError):
            self.decide(insufficient, adopt_payload())

    def test_threshold_pairs_and_regression_constraints_block_adopt(self):
        cases = [
            {
                "business_thresholds": DecisionThresholds(min_improvement_pp=12.0),
            },
            {"business_thresholds": DecisionThresholds(min_pairs=10)},
            {
                "comparison_analysis": ComparisonAnalysis(
                    metric="relevant_fact_value_covered",
                    n_pairs=9,
                    mean_delta_pp=11.11,
                    ci95_low_pp=0.01,
                    ci95_high_pp=22.2,
                    regressed_query_ids=("regressed",),
                    evidence_status="sufficient",
                ),
                "business_thresholds": DecisionThresholds(max_regressed_queries=0),
            },
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                data = positive_input().model_copy(update=overrides)
                with self.assertRaises(AgentOutputError):
                    self.decide(data, adopt_payload())

    def test_contract_validation_and_adopt_requires_next_steps(self):
        with self.assertRaises(Exception):
            DecisionVerificationResult(
                query_id="q1", status="reject", reasons=()
            )
        with self.assertRaises(Exception):
            ComparisonAnalysis(
                metric="m", n_pairs=1, mean_delta_pp=1.0, ci95_low_pp=0.0
            )
        missing_next = adopt_payload()
        missing_next["next_steps"] = []
        with self.assertRaises(AgentOutputError):
            self.decide(positive_input(), missing_next)
        self.assertEqual(
            DecisionResult(action="rollback", reason="not improved").action,
            "rollback",
        )

    def test_task_graph_routes_decision(self):
        from agentgeo.agents.task_graph import ExecutionContext

        context = ExecutionContext()
        context.put("decision_input", regression_input())
        executor = SimpleTaskExecutor(
            diagnosis=object(),
            optimization=object(),
            verification=object(),
            budget=budget(),
            context=context,
            decision=DecisionAgent(RecordingJSONModel(rollback_payload()), budget()),
        )
        task = AgentTask(
            task_id="d1",
            agent=AgentType.DECISION,
            input_refs=("decision_input",),
        )
        result = asyncio.run(executor.execute_task(task))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.output_refs, ("decision_result",))
        self.assertEqual(context.get("decision_result").action, "rollback")


class IntervalTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_rate_improvement_reverses_interval(self):
        data = agents.DecisionInput(
            decision_id="d", comparison_analysis=dict(
                metric="fact_error_rate", n_pairs=20, mean_delta_pp=-20,
                ci95_low_pp=-40, ci95_high_pp=-5,
            ), verification_results=[dict(query_id="entity", status="pass")],
        )
        self.assertEqual(data.comparison_analysis.improvement_interval, (5.0, 40.0))
        result = await agents.DecisionAgent(None, llm.BudgetTracker(build_entity_task().budget)).decide(data)
        self.assertEqual(result.action, "adopt")


if __name__ == "__main__":
    unittest.main()
