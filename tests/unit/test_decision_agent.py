"""M5.2 决策 Agent：R4 复现、采纳门槛、失败归因与任务图路由。"""
from __future__ import annotations

import asyncio
import json
import unittest

from geo_platform.agents import (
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
from geo_platform.agents.base import AgentOutputError
from geo_platform.core import BudgetLimits, TokenUsage
from geo_platform.llm import BudgetTracker, ChatResponse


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


def r4_input() -> DecisionInput:
    """2026-12-18 R4 留出题：S3 v2 2/6 vs S1 4/6，证据不足，不晋级。"""
    return DecisionInput(
        decision_id="r4-decision",
        baseline_metrics={
            "relevant_fact_value_covered": 4 / 6,
            "supported_recommendation_rate": 0.0,
        },
        candidate_metrics={
            "relevant_fact_value_covered": 2 / 6,
            "supported_recommendation_rate": 0.0,
        },
        verification_results=(),
        business_thresholds=DecisionThresholds(
            min_improvement_pp=0.0,
            max_cost_cny=0.0,
            require_ci_excludes_zero=True,
            min_pairs=6,
            max_regressed_queries=0,
        ),
        comparison_analysis=ComparisonAnalysis(
            baseline_name="S1",
            candidate_name="S3_v2",
            metric="relevant_fact_value_covered",
            n_pairs=6,
            mean_delta_pp=-33.33,
            ci95_low_pp=-100.0,
            ci95_high_pp=0.0,
            regressed_query_ids=("r2_h01", "r2_h02"),
            evidence_status="insufficient",
        ),
        candidate_cost_cny=0.0,
        failure_attribution=(),
    )


def positive_input() -> DecisionInput:
    """S3 v2 比 S1 多 1 个覆盖、成本 0 的可采纳样例。"""
    return DecisionInput(
        decision_id="coverage-gain-adopt",
        baseline_metrics={"relevant_fact_value_covered": 4 / 11},
        candidate_metrics={"relevant_fact_value_covered": 5 / 11},
        verification_results=(
            DecisionVerificationResult(query_id="r2_d06", status="pass"),
        ),
        business_thresholds=DecisionThresholds(
            min_improvement_pp=0.0,
            max_cost_cny=0.0,
            require_ci_excludes_zero=True,
            min_pairs=9,
            max_regressed_queries=0,
        ),
        comparison_analysis=ComparisonAnalysis(
            baseline_name="S1",
            candidate_name="S3_v2",
            metric="relevant_fact_value_covered",
            n_pairs=9,
            mean_delta_pp=11.11,
            ci95_low_pp=0.01,
            ci95_high_pp=22.2,
            improved_query_ids=("r2_d06",),
            regressed_query_ids=(),
            evidence_status="sufficient",
        ),
        candidate_cost_cny=0.0,
        failure_attribution=(),
    )


def adopt_payload() -> dict:
    return {
        "action": "adopt",
        "reason": "S3 v2 比 S1 多 1 个覆盖（+11.11pp），95% CI 排除 0，成本 0，无核验拦截。",
        "next_steps": ["在下一轮同条件下复测，保留配对样本。"],
        "risk_flags": ["结果仅基于开发集，不能外推。"],
    }


def rollback_payload() -> dict:
    return {
        "action": "rollback",
        "reason": "S3 v2 2/6 低于 S1 4/6（-33.33pp），95% CI [-100,0] 包含 0；证据状态 insufficient，不满足 adopt。",
        "next_steps": ["保留 S3 v2 作为冻结候选，但不晋级；如需继续，应使用新留出题。"],
        "risk_flags": ["本轮为固定响应的 flow_only，不是真实模型效果证据。"],
    }


class DecisionAgentTests(unittest.TestCase):
    def decide(self, decision_input: DecisionInput, payload: dict):
        model = RecordingJSONModel(payload)
        agent = DecisionAgent(model, budget())
        result = asyncio.run(agent.decide(decision_input))
        return result, model

    def test_reproduces_r4_not_promoted_rollback(self):
        result, model = self.decide(r4_input(), rollback_payload())
        self.assertEqual(result.action, "rollback")
        self.assertIn("33.33", result.reason)
        prompt = model.requests[0].messages[-1].content
        self.assertIn("mean_delta_pp=-33.33", prompt)
        self.assertIn("evidence_status", prompt)
        self.assertIn("evidence_status\": \"insufficient", prompt)
        self.assertIn("包含 0", prompt)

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
            "next_steps": ["换真实 LLM 回答器重新验证 S1 vs S3 v2。"],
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
                        query_id="r2_d06",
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
                    regressed_query_ids=("r2_d01",),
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
        from geo_platform.agents.task_graph import ExecutionContext

        context = ExecutionContext()
        context.put("decision_input", r4_input())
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


if __name__ == "__main__":
    unittest.main()
