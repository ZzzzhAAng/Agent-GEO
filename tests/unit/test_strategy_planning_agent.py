"""M5.1 策略规划 Agent：诊断假设 → 排序行动计划。"""
from __future__ import annotations

import asyncio
import copy
import json
import unittest
from datetime import datetime, timezone

from geo_platform.agents import (
    AgentTask,
    AgentType,
    DiagnosisDecision,
    DiagnosisHypothesis,
    ExpectedMetric,
    SimpleTaskExecutor,
    StrategyConstraints,
    StrategyPlanningAgent,
    TaskStatus,
)
from geo_platform.agents.base import AgentOutputError
from geo_platform.core import (
    ALLOWED_TOOLS,
    BudgetLimits,
    Fact,
    FactReviewStatus,
    FactVisibility,
    TokenUsage,
)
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
    model = "strategy-fake"

    def __init__(self, payload):
        self.payload = payload
        self.requests = []
        self.budgets = []

    async def ainvoke(self, request, *, budget=None):
        self.requests.append(request)
        self.budgets.append(budget)
        return ChatResponse(
            content=json.dumps(self.payload, ensure_ascii=False),
            model=self.model,
            finish_reason="stop",
            usage=TokenUsage(
                prompt_tokens=20,
                completion_tokens=10,
                total_tokens=30,
            ),
            attempts=1,
        )


class StaticJSONModel:
    model = "strategy-fake"

    def __init__(self, payload):
        self.payload = payload

    async def ainvoke(self, request, *, budget=None):
        return ChatResponse(
            content=json.dumps(self.payload, ensure_ascii=False),
            model=self.model,
            finish_reason="stop",
            usage=TokenUsage(
                prompt_tokens=20,
                completion_tokens=10,
                total_tokens=30,
            ),
            attempts=1,
        )


def approved_fact(fact_id: str, attribute: str, value: str) -> Fact:
    return Fact(
        fact_id=fact_id,
        entity_id="e_rt",
        attribute=attribute,
        value=value,
        source_ref="official-site",
        review_status=FactReviewStatus.APPROVED,
        visibility=FactVisibility.PUBLIC,
        reviewed_by="事实负责人",
        reviewed_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
    )


def editable_decision(required=("f05_deployment_scope",)) -> DiagnosisDecision:
    return DiagnosisDecision(
        action="edit",
        root_cause="DEPLOYMENT_SCOPE_AMBIGUITY",
        explanation="回答没有说明标准版与企业版的部署范围差异。",
        key_deficiency="部署方式的版本限制未说明",
        evidence="基线回答未提版本限制。",
        required_fact_ids=required,
        severity="high",
    )


def no_change_decision() -> DiagnosisDecision:
    return DiagnosisDecision(
        action="no_change",
        root_cause="NO_ACTIONABLE_GAP",
        explanation="没有可行动的内容缺口。",
        key_deficiency="无",
        required_fact_ids=(),
        severity="low",
    )


def five_hypotheses(two_edit: bool = False) -> tuple[DiagnosisHypothesis, ...]:
    """R2 的 1 个 edit + 4 个 no_change 失败案例。"""
    rows = [
        ("h_case_01", "r2_d06", "澄川排产云的标准版能部署在企业内网吗？", editable_decision()),
        ("h_case_02", "r2_d07", "澄川排产云能和 ERP 系统对接吗？", no_change_decision()),
        ("h_case_03", "r2_d08", "澄川排产云支持 MES 接口吗？", no_change_decision()),
        ("h_case_04", "r2_d03", "制造企业选择高级排程软件时应该关注哪些能力？", no_change_decision()),
        ("h_case_05", "r2_d09", "澄川排产云和峰岚排程相比有什么不同？", no_change_decision()),
    ]
    if two_edit:
        rows[1] = ("h_case_02", "r2_d07", rows[1][2], editable_decision())
    return tuple(
        DiagnosisHypothesis(
            hypothesis_id=hid,
            query_id=query_id,
            query_text=query_text,
            diagnosis=decision,
        )
        for hid, query_id, query_text, decision in rows
    )


def valid_payload() -> dict:
    return {
        "plan_id": "strategy-r2-001",
        "ranked_actions": [
            {
                "rank": 1,
                "action_plan": {
                    "plan_id": "plan-r2-001",
                    "query_id": "r2_d06",
                    "target_gap": "部署方式的版本限制未说明",
                    "selected_tool": "entity_injection",
                    "fact_ids": ["f05_deployment_scope"],
                    "priority": "high",
                    "expected_metrics": ["required_fact_coverage"],
                },
                "rationale": "唯一有直接可补事实缺口的 edit 诊断，且与人工判断的 case_01 一致。",
                "confidence": 0.82,
                "expected_metrics": [
                    {
                        "query_id": "r2_d06",
                        "metric": "required_fact_coverage",
                        "direction": "increase",
                        "expected_delta": 0.25,
                        "rationale": "f05 的澄清句就地改写后预期被回答采纳。",
                    }
                ],
            }
        ],
        "deferred_query_ids": ["r2_d07", "r2_d08", "r2_d03", "r2_d09"],
        "risk_assessment": {
            "level": "medium",
            "factors": ["旧含糊句仍可能被抽取式回答器优先选中"],
            "mitigations": ["采用就地改写而非文末追加，发布前保留复测"],
        },
        "rationale": "优先做唯一有诊断依据的 case_01，其余 4 题无内容缺口。",
    }


class StrategyPlanningAgentTests(unittest.TestCase):
    def setUp(self):
        self.budget = budget()
        self.facts = (
            approved_fact(
                "f05_deployment_scope",
                "部署方式",
                "标准版仅支持公有云部署，企业版支持私有化部署。",
            ),
            approved_fact("f09_integration", "系统集成", "提供 ERP 和 MES 标准接口。"),
        )
        self.hypotheses = five_hypotheses()
        self.constraints = StrategyConstraints(max_actions=5)

    def plan(self, payload, **kwargs):
        agent = StrategyPlanningAgent(StaticJSONModel(payload), self.budget)
        return asyncio.run(
            agent.plan(
                hypotheses=self.hypotheses,
                approved_facts=self.facts,
                constraints=self.constraints,
                allowed_tools=kwargs.pop("allowed_tools", ALLOWED_TOOLS),
                **kwargs,
            )
        )

    def test_plan_from_r2_five_hypotheses_ranks_case_01_first(self):
        model = RecordingJSONModel(valid_payload())
        agent = StrategyPlanningAgent(model, self.budget)
        plan = asyncio.run(
            agent.plan(
                hypotheses=self.hypotheses,
                approved_facts=self.facts,
                constraints=self.constraints,
                allowed_tools=ALLOWED_TOOLS,
            )
        )

        self.assertEqual(len(plan.ranked_actions), 1)
        first = plan.ranked_actions[0]
        self.assertEqual(first.rank, 1)
        self.assertEqual(first.action_plan.query_id, "r2_d06")
        self.assertEqual(first.action_plan.fact_ids, ("f05_deployment_scope",))
        self.assertEqual(first.expected_metrics[0].query_id, "r2_d06")
        self.assertEqual(
            plan.deferred_query_ids,
            ("r2_d07", "r2_d08", "r2_d03", "r2_d09"),
        )
        self.assertEqual(len(model.requests), 1)
        self.assertIs(model.budgets[0], self.budget)
        prompt = model.requests[0].messages[-1].content
        for query_id in ("r2_d06", "r2_d07", "r2_d08", "r2_d03", "r2_d09"):
            self.assertIn(query_id, prompt)

    def test_expected_metrics_are_bound_to_action_query(self):
        payload = valid_payload()
        payload["ranked_actions"][0]["expected_metrics"][0]["query_id"] = "r2_d07"
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

    def test_rejects_action_for_non_edit_hypothesis(self):
        payload = valid_payload()
        action = payload["ranked_actions"][0]
        action["action_plan"]["query_id"] = "r2_d07"
        action["action_plan"]["selected_tool"] = "structure_optimization"
        action["action_plan"]["fact_ids"] = []
        action["expected_metrics"][0]["query_id"] = "r2_d07"
        payload["deferred_query_ids"] = [q for q in payload["deferred_query_ids"] if q != "r2_d07"]
        with self.assertRaises(AgentOutputError) as context:
            self.plan(payload)
        self.assertIn("非 edit", str(context.exception))

    def test_rejects_unapproved_fact_and_unknown_fact(self):
        pending = self.facts[0].model_copy(
            update={
                "review_status": FactReviewStatus.PENDING,
                "reviewed_by": None,
                "reviewed_at": None,
            }
        )
        agent = StrategyPlanningAgent(StaticJSONModel(valid_payload()), self.budget)
        with self.assertRaises(ValueError):
            asyncio.run(
                agent.plan(
                    hypotheses=self.hypotheses,
                    approved_facts=(pending, self.facts[1]),
                    constraints=self.constraints,
                    allowed_tools=ALLOWED_TOOLS,
                )
            )

        payload = valid_payload()
        payload["ranked_actions"][0]["action_plan"]["fact_ids"] = ["f99_unknown"]
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

    def test_rejects_disallowed_tool_and_fact_outside_diagnosis(self):
        with self.assertRaises(AgentOutputError):
            self.plan(valid_payload(), allowed_tools=frozenset({"structure_optimization"}))

        payload = valid_payload()
        payload["ranked_actions"][0]["action_plan"]["fact_ids"] = ["f09_integration"]
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

    def test_rejects_rank_gap_duplicate_query_and_action_limit(self):
        payload = valid_payload()
        payload["ranked_actions"][0]["rank"] = 2
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

        two = valid_payload()
        second = copy.deepcopy(two["ranked_actions"][0])
        second["rank"] = 2
        second["action_plan"]["plan_id"] = "plan-r2-002"
        second["expected_metrics"][0]["query_id"] = "r2_d07"
        two["ranked_actions"].append(second)
        self.hypotheses = five_hypotheses(two_edit=True)
        self.constraints = StrategyConstraints(max_actions=1)
        with self.assertRaises(AgentOutputError):
            self.plan(two)

    def test_high_risk_requires_mitigation_and_empty_plan_allowed(self):
        payload = valid_payload()
        payload["risk_assessment"] = {"level": "high", "factors": ["证据不足"], "mitigations": []}
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

        empty = {
            "plan_id": "strategy-r2-empty",
            "ranked_actions": [],
            "deferred_query_ids": ["r2_d06", "r2_d07", "r2_d08", "r2_d03", "r2_d09"],
            "risk_assessment": {"level": "low", "factors": [], "mitigations": []},
            "rationale": "所有诊断均无可用事实，暂不行动。",
        }
        plan = self.plan(empty)
        self.assertEqual(plan.ranked_actions, ())
        self.assertEqual(len(plan.deferred_query_ids), 5)

    def test_task_graph_routes_strategy_planning(self):
        from geo_platform.agents.task_graph import ExecutionContext

        context = ExecutionContext()
        context.put("hypotheses", self.hypotheses)
        context.put("approved_facts", self.facts)
        context.put("strategy_constraints", self.constraints)
        executor = SimpleTaskExecutor(
            diagnosis=object(),
            optimization=object(),
            verification=object(),
            budget=self.budget,
            context=context,
            strategy_planning=StrategyPlanningAgent(
                StaticJSONModel(valid_payload()), self.budget
            ),
        )
        task = AgentTask(
            task_id="p1",
            agent=AgentType.STRATEGY_PLANNING,
            input_refs=("hypotheses", "approved_facts", "strategy_constraints"),
            allowed_tools=ALLOWED_TOOLS,
        )
        result = asyncio.run(executor.execute_task(task))
        self.assertEqual(result.status, TaskStatus.SUCCESS)
        self.assertEqual(result.output_refs, ("strategy_plan",))
        self.assertEqual(
            context.get("strategy_plan").ranked_actions[0].action_plan.query_id,
            "r2_d06",
        )

    def test_expected_metric_contract_validates_delta_and_query(self):
        metric = ExpectedMetric(
            query_id="r2_d06",
            metric="required_fact_coverage",
            direction="increase",
            expected_delta=0.25,
            rationale="补上 f05 的执行条件",
        )
        self.assertEqual(metric.query_id, "r2_d06")
        with self.assertRaises(Exception):
            ExpectedMetric(
                query_id="r2_d06",
                metric="required_fact_coverage",
                direction="increase",
                expected_delta=2.0,
                rationale="超出合法范围",
            )


if __name__ == "__main__":
    unittest.main()
