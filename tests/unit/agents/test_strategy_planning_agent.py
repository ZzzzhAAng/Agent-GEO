"""策略规划的诊断依据、工具授权与行动排序。"""
from __future__ import annotations

import asyncio
import copy
import json
import unittest
from unittest.mock import AsyncMock

from agentgeo.agents import (
    AgentTask,
    AgentType,
    AssessmentOutcome,
    DiagnosisAgent,
    DiagnosisDecision,
    DiagnosisHypothesis,
    ExpectedMetric,
    OptimizationAgent,
    SimpleTaskExecutor,
    StrategyConstraints,
    StrategyPlanningAgent,
    TaskStatus,
)
from agentgeo.agents.base import AgentOutputError
from agentgeo.core import (
    ALLOWED_TOOLS,
    BudgetLimits,
    Fact,
    FactReviewStatus,
    FactVisibility,
    QueryItem,
    TokenUsage,
)
from agentgeo.llm import BudgetTracker, ChatResponse
from tests.fixtures.assets import make_version
from tests.fixtures.entities import NOW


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
        reviewed_at=NOW,
    )


def editable_decision(required=("deployment_scope",)) -> DiagnosisDecision:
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


def planning_hypotheses(two_edit: bool = False) -> tuple[DiagnosisHypothesis, ...]:
    """用独立的问题 ID 核对行动、指标和暂缓列表之间的对应关系。"""
    rows = [
        ("deployment", "标准版支持本地部署吗？", editable_decision()),
        ("versions", "哪些版本可以本地部署？", editable_decision() if two_edit else no_change_decision()),
        ("integration", "能否连接外部系统？", no_change_decision()),
        ("selection", "选型时需要考虑哪些条件？", no_change_decision()),
        ("comparison", "甲产品与乙产品有什么区别？", no_change_decision()),
    ]
    return tuple(
        DiagnosisHypothesis(hypothesis_id=f"hypothesis-{key}", query_id=key, query_text=text, diagnosis=decision)
        for key, text, decision in rows
    )


def valid_payload() -> dict:
    return {
        "plan_id": "strategy-001",
        "ranked_actions": [
            {
                "rank": 1,
                "action_plan": {
                    "plan_id": "plan-001",
                    "query_id": "deployment",
                    "target_gap": "部署方式的版本限制未说明",
                    "selected_tool": "entity_injection",
                    "fact_ids": ["deployment_scope"],
                    "priority": "high",
                    "expected_metrics": ["required_fact_coverage"],
                },
                "rationale": "部署问题有明确的事实缺口和依据。",
                "confidence": 0.82,
                "expected_metrics": [
                    {
                        "query_id": "deployment",
                        "metric": "required_fact_coverage",
                        "direction": "increase",
                        "expected_delta": 0.25,
                        "rationale": "明确版本限制可提高事实覆盖率。",
                    }
                ],
            }
        ],
        "deferred_query_ids": ["versions", "integration", "selection", "comparison"],
        "risk_assessment": {
            "level": "medium",
            "factors": ["旧含糊句仍可能被抽取式回答器优先选中"],
            "mitigations": ["原位修改，发布前复测"],
        },
        "rationale": "仅处理需编辑的问题。",
    }


class StrategyPlanningAgentTests(unittest.TestCase):
    def setUp(self):
        self.budget = budget()
        self.facts = (
            approved_fact(
                "deployment_scope",
                "部署方式",
                "标准版仅支持公有云部署，企业版支持私有化部署。",
            ),
            approved_fact("integration_scope", "系统集成", "提供标准数据接口。"),
        )
        self.hypotheses = planning_hypotheses()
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

    def test_only_actionable_query_is_ranked_and_others_are_deferred(self):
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
        self.assertEqual(first.action_plan.query_id, "deployment")
        self.assertEqual(first.action_plan.fact_ids, ("deployment_scope",))
        self.assertEqual(first.expected_metrics[0].query_id, "deployment")
        self.assertEqual(
            plan.deferred_query_ids,
            ("versions", "integration", "selection", "comparison"),
        )
        self.assertEqual(len(model.requests), 1)
        self.assertIs(model.budgets[0], self.budget)
        prompt = model.requests[0].messages[-1].content
        for query_id in ("deployment", "versions", "integration", "selection", "comparison"):
            self.assertIn(query_id, prompt)

    def test_intent_gap_can_only_use_approved_facts_and_matching_tool(self):
        base = self.hypotheses[0]
        for cause, tool in (("SEMANTIC_IRRELEVANCE", "entity_injection"),
                            ("BURIED_ANSWER", "bluf_optimization"),
                            ("STRUCTURAL_WEAKNESS", "structure_optimization")):
            facts = () if cause == "STRUCTURAL_WEAKNESS" else base.diagnosis.required_fact_ids
            diagnosis = base.diagnosis.model_copy(update={"root_cause": cause, "required_fact_ids": facts})
            self.hypotheses = (base.model_copy(update={"diagnosis": diagnosis}), *self.hypotheses[1:])
            self.assertEqual(diagnosis.eligible_tools(ALLOWED_TOOLS), {tool})
            for selected in ALLOWED_TOOLS:
                payload = valid_payload()
                payload["ranked_actions"][0]["action_plan"].update(
                    selected_tool=selected,
                    fact_ids=[] if selected == "structure_optimization" else ["deployment_scope"],
                )
                with self.subTest(cause=cause, selected=selected):
                    if selected == tool:
                        self.assertEqual(self.plan(payload).ranked_actions[0].action_plan.selected_tool, tool)
                    else:
                        with self.assertRaises(AgentOutputError):
                            self.plan(payload)

    def test_diagnosis_requests_evidence_instead_of_rewriting_without_facts(self):
        args = dict(query=QueryItem(query_id="q", text="哪些版本支持？"),
                    target=make_version(entity_id="e_rt"), approved_facts=self.facts,
                    assessment=AssessmentOutcome(status="ok", answer="未提及"), allowed_tools=ALLOWED_TOOLS)
        payload = editable_decision(required=()).model_dump()
        payload["root_cause"] = "SEMANTIC_IRRELEVANCE"
        agent = DiagnosisAgent(StaticJSONModel(payload), self.budget)
        self.assertEqual(asyncio.run(agent.diagnose(**args)).action, "needs_evidence")
        payload["root_cause"] = "STRUCTURAL_WEAKNESS"
        self.assertEqual(asyncio.run(agent.diagnose(**args)).action, "edit")
        payload["required_fact_ids"] = ["deployment_scope"]
        with self.assertRaises(AgentOutputError):
            asyncio.run(agent.diagnose(**args))
        model = RecordingJSONModel(payload)
        args["approved_facts"] = (self.facts[0].model_copy(update={"visibility": FactVisibility.INTERNAL}),)
        with self.assertRaisesRegex(AgentOutputError, "未批准公开"):
            asyncio.run(DiagnosisAgent(model, self.budget).diagnose(**args))
        self.assertFalse(model.requests)

    def test_direct_page_edit_enforces_the_same_intent_and_fact_constraints(self):
        model = RecordingJSONModel(dict(tool_name="entity_injection", target_chunk_index=0,
                                       fact_ids=["deployment_scope"], reasoning="澄清版本"))
        executor = AsyncMock()
        executor.execute_tool_async.return_value = ("<p>企业版支持私有化部署。</p>", [])
        editor = OptimizationAgent(model, self.budget, tool_executor=executor)
        decision = editable_decision().model_copy(update={"root_cause": "SEMANTIC_IRRELEVANCE"})
        args = dict(query=QueryItem(query_id="q", text="哪个版本支持？"), current_version=make_version(entity_id="e_rt"),
                    approved_facts=self.facts, diagnosis=decision)
        with self.assertRaises(AgentOutputError):
            asyncio.run(editor.optimize(**args, allowed_tools=frozenset({"structure_optimization"})))
        self.assertFalse(model.requests)
        asyncio.run(editor.optimize(**args, allowed_tools=ALLOWED_TOOLS))
        self.assertNotIn("integration_scope", model.requests[0].messages[-1].content)
        call = executor.execute_tool_async.await_args.kwargs
        self.assertEqual(call["tool_arguments"], {"missing_entities": self.facts[0].statement()})
        self.assertEqual(call["core_idea"], decision.key_deficiency)
        model.payload.update(fact_ids=["integration_scope"])
        with self.assertRaises(AgentOutputError):
            asyncio.run(editor.optimize(**args, allowed_tools=ALLOWED_TOOLS))
        model.payload.update(tool_name="structure_optimization", fact_ids=[])
        with self.assertRaises(AgentOutputError):
            asyncio.run(editor.optimize(**args, allowed_tools=ALLOWED_TOOLS))
        executor.execute_tool_async.assert_awaited_once()

    def test_expected_metrics_are_bound_to_action_query(self):
        payload = valid_payload()
        payload["ranked_actions"][0]["expected_metrics"][0]["query_id"] = "versions"
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

    def test_rejects_action_for_non_edit_hypothesis(self):
        payload = valid_payload()
        action = payload["ranked_actions"][0]
        action["action_plan"]["query_id"] = "versions"
        action["action_plan"]["selected_tool"] = "structure_optimization"
        action["action_plan"]["fact_ids"] = []
        action["expected_metrics"][0]["query_id"] = "versions"
        payload["deferred_query_ids"] = [q for q in payload["deferred_query_ids"] if q != "versions"]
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
        payload["ranked_actions"][0]["action_plan"]["fact_ids"] = ["integration_scope"]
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
        second["action_plan"]["plan_id"] = "plan-002"
        second["expected_metrics"][0]["query_id"] = "versions"
        two["ranked_actions"].append(second)
        self.hypotheses = planning_hypotheses(two_edit=True)
        self.constraints = StrategyConstraints(max_actions=1)
        with self.assertRaises(AgentOutputError):
            self.plan(two)

    def test_high_risk_requires_mitigation_and_empty_plan_allowed(self):
        payload = valid_payload()
        payload["risk_assessment"] = {"level": "high", "factors": ["证据不足"], "mitigations": []}
        with self.assertRaises(AgentOutputError):
            self.plan(payload)

        empty = {
            "plan_id": "strategy-empty",
            "ranked_actions": [],
            "deferred_query_ids": ["deployment", "versions", "integration", "selection", "comparison"],
            "risk_assessment": {"level": "low", "factors": [], "mitigations": []},
            "rationale": "所有诊断均无可用事实，暂不行动。",
        }
        plan = self.plan(empty)
        self.assertEqual(plan.ranked_actions, ())
        self.assertEqual(len(plan.deferred_query_ids), 5)

    def test_task_graph_routes_strategy_planning(self):
        from agentgeo.agents.task_graph import ExecutionContext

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
            "deployment",
        )

    def test_expected_metric_contract_validates_delta_and_query(self):
        metric = ExpectedMetric(
            query_id="deployment",
            metric="required_fact_coverage",
            direction="increase",
            expected_delta=0.25,
            rationale="补上部署条件",
        )
        self.assertEqual(metric.query_id, "deployment")
        with self.assertRaises(Exception):
            ExpectedMetric(
                query_id="deployment",
                metric="required_fact_coverage",
                direction="increase",
                expected_delta=2.0,
                rationale="超出合法范围",
            )


if __name__ == "__main__":
    unittest.main()
