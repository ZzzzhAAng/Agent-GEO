"""策略规划子 Agent：诊断假设 → 排序行动计划 + 预期指标。

总纲②接口。它只基于诊断假设、已批准事实、资产摘要和预算约束进行排序，
不能批准新事实，也不能为 non-edit 诊断生成行动。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from agentgeo.core.protocols import LOCAL_EDIT_TOOLS
from agentgeo.core import (
    ALLOWED_TOOLS,
    ContentVersion,
    Fact,
    FactReviewStatus,
    FactVisibility,
)
from agentgeo.llm import BudgetTracker, ChatModel

from .base import AgentOutputError, invoke_json
from .contracts import (
    DiagnosisHypothesis,
    StrategyConstraints,
    StrategyPlan,
)


SYSTEM_PROMPT = """你是企业 GEO 的策略规划子 Agent。

你只根据用户消息中的诊断假设、已批准事实、资产摘要、预算约束和历史表现做判断。
不能使用外部知识，不能编造或批准企业事实，不能为 no_change / needs_evidence 的诊断生成行动。

只输出一个 JSON 对象，结构：
{
  "plan_id": "strategy-plan-1",
  "ranked_actions": [
    {
      "rank": 1,
      "action_plan": {
        "plan_id": "plan-1",
        "query_id": "诊断中的 query_id",
        "target_gap": "要解决的具体缺口",
        "selected_tool": "从该题 eligible_tools 中选择一项",
        "fact_ids": ["只能来自该诊断的 required_fact_ids"],
        "priority": "high | medium | low",
        "expected_metrics": ["metric 名称"]
      },
      "rationale": "为什么排在这个位置",
      "confidence": 0.0,
      "expected_metrics": [
        {
          "query_id": "与 action_plan 相同",
          "metric": "target_mentioned | supported_recommendation | factual_accuracy | required_fact_coverage",
          "direction": "increase | unchanged | decrease",
          "expected_delta": 0.0,
          "rationale": "预期依据"
        }
      ]
    }
  ],
  "deferred_query_ids": ["暂不行动或证据不足的 query_id"],
  "risk_assessment": {
    "level": "low | medium | high",
    "factors": ["风险因素"],
    "mitigations": ["缓解措施"]
  },
  "rationale": "整体排序逻辑"
}

规则：
1. 只能为 action=edit 的诊断安排 ranked_actions；no_change / needs_evidence 放入 deferred_query_ids。
2. ranked_actions 的 rank 必须从 1 连续递增，且数量不超过 constraints.max_actions。
3. 核对问题意图和适用范围。缺失或含糊的表达用 entity_injection，埋藏的答案用 bluf_optimization。
   两者必须选择诊断指定的批准事实。纯排版用 structure_optimization，fact_ids 为空。
   每题只能从 eligible_tools 中选择。没有合适工具时暂缓，不得拼接问题关键词或扩大产品能力。
4. 每个 ranked action 必须至少给一个 expected_metrics，且 query_id 必须等于该 action 的 query_id；
   expected_delta 按 0–1 比例差填写（例如 +0.25）。
5. 排序依据：影响面、成功概率、证据充分度、改动成本、风险；高风险动作必须给出缓解措施。
6. 没有可行动证据时 ranked_actions 可以为空；不要为了凑数制造行动。
7. 不得引用诊断和批准事实之外的信息；不能自行批准新事实。
"""


def _hypotheses_payload(hypotheses: tuple[DiagnosisHypothesis, ...], allowed_tools: frozenset[str]) -> str:
    return json.dumps(
        [
            {
                "hypothesis_id": hypothesis.hypothesis_id,
                "query_id": hypothesis.query_id,
                "query_text": hypothesis.query_text,
                "diagnosis": hypothesis.diagnosis.model_dump(mode="json"),
                "eligible_tools": sorted(hypothesis.diagnosis.eligible_tools(allowed_tools)),
            }
            for hypothesis in hypotheses
        ],
        ensure_ascii=False,
        indent=2,
    )


def _facts_payload(facts: tuple[Fact, ...]) -> str:
    return json.dumps(
        [
            {
                "fact_id": fact.fact_id,
                "attribute": fact.attribute,
                "value": fact.display_value,
                "conditions": list(fact.conditions),
                "applies_to_version": fact.applies_to_version,
                "source_ref": fact.source_ref,
            }
            for fact in facts
        ],
        ensure_ascii=False,
        indent=2,
    )


def _asset_summary(assets: tuple[ContentVersion, ...]) -> list[dict[str, object]]:
    """只给资产元信息和短摘要，避免把整页 HTML 塞进规划提示词。"""
    return [
        {
            "version_id": asset.version_id,
            "entity_id": asset.entity_id,
            "version_number": asset.version_number,
            "html_excerpt": asset.html[:1200],
        }
        for asset in assets
    ]


def _validate_inputs(
    *,
    hypotheses: tuple[DiagnosisHypothesis, ...],
    approved_facts: tuple[Fact, ...],
) -> None:
    hypothesis_ids = [item.hypothesis_id for item in hypotheses]
    query_ids = [item.query_id for item in hypotheses]
    if len(set(hypothesis_ids)) != len(hypothesis_ids):
        raise ValueError("hypotheses 的 hypothesis_id 不能重复")
    if len(set(query_ids)) != len(query_ids):
        raise ValueError("hypotheses 的 query_id 不能重复")
    fact_ids = [fact.fact_id for fact in approved_facts]
    if len(set(fact_ids)) != len(fact_ids):
        raise ValueError("approved_facts 不能包含重复 fact_id")
    for fact in approved_facts:
        if fact.review_status != FactReviewStatus.APPROVED:
            raise ValueError("策略规划只能使用已批准事实")
        if fact.visibility != FactVisibility.PUBLIC:
            raise ValueError("策略规划只能使用允许公开的事实")


def _validate_plan(
    plan: StrategyPlan,
    *,
    hypotheses: tuple[DiagnosisHypothesis, ...],
    approved_facts: tuple[Fact, ...],
    constraints: StrategyConstraints,
    allowed_tools: frozenset[str],
) -> None:
    hypotheses_by_query = {item.query_id: item for item in hypotheses}
    facts_by_id = {fact.fact_id for fact in approved_facts}

    if len(plan.ranked_actions) > constraints.max_actions:
        raise AgentOutputError(
            f"行动计划数 {len(plan.ranked_actions)} 超过 max_actions={constraints.max_actions}"
        )

    for action in plan.ranked_actions:
        action_plan = action.action_plan
        hypothesis = hypotheses_by_query.get(action_plan.query_id)
        if hypothesis is None:
            raise AgentOutputError("行动计划引用了不存在的诊断 query_id")
        if hypothesis.diagnosis.action != "edit":
            raise AgentOutputError("不能为非 edit 诊断生成行动计划")
        if action_plan.selected_tool not in hypothesis.diagnosis.eligible_tools(allowed_tools):
            raise AgentOutputError(
                f"工具与本题诊断或授权不符：{action_plan.selected_tool}"
            )
        unknown_facts = set(action_plan.fact_ids) - facts_by_id
        if unknown_facts:
            raise AgentOutputError(
                "行动计划引用了未批准的 fact_id：" + ", ".join(sorted(unknown_facts))
            )
        if not set(action_plan.fact_ids) <= set(
            hypothesis.diagnosis.required_fact_ids
        ):
            raise AgentOutputError(
                "行动计划只能使用该诊断 required_fact_ids 指定的事实"
            )
        for expected in action.expected_metrics:
            if expected.query_id not in hypotheses_by_query:
                raise AgentOutputError("预期指标引用了不存在的 query_id")

    unknown_deferred = set(plan.deferred_query_ids) - set(hypotheses_by_query)
    if unknown_deferred:
        raise AgentOutputError(
            "deferred_query_ids 引用了不存在的 query_id：" + ", ".join(sorted(unknown_deferred))
        )


class StrategyPlanningAgent:
    async def plan_entity(self, *, task, diagnoses, edit_tool=None, allowed_edit_tools=None, entity_metrics=()):
        """只允许模型建议可行动缺口的优先次序，程序合并和裁剪行动。"""
        from agentgeo.optimization import EntityOptimizationPlanner

        from agentgeo.optimization.planning.budget import DEFAULT_ACTION_BUDGETS

        # 本地规则、补证及纠错草稿不需要模型调用，也没有模型费用。
        caps = {}
        for key, cap in DEFAULT_ACTION_BUDGETS.items():
            # 每项行动只使用一个工具，自动模式的本地行动在选型后归零模型额度。
            limits = {"max_tool_calls": min(1, cap.max_tool_calls)}
            if key != "edit_existing_asset" or edit_tool in LOCAL_EDIT_TOOLS:
                limits.update(max_model_calls=0, max_tokens=0, max_cost_cny=Decimal("0"))
            caps[key] = cap.model_copy(update=limits)
        planner = EntityOptimizationPlanner(
            action_budgets=caps, entity_metrics=entity_metrics, edit_tool=edit_tool, allowed_edit_tools=allowed_edit_tools,
        )
        order = None
        if self._model is not None:
            candidates = planner.options(
                task=task, diagnoses=diagnoses, model_id=getattr(self._model, "model", None),
            )
            if len(candidates) > 1:
                payload = await invoke_json(
                    self._model, self._budget,
                    system_prompt="根据实体目标排序。仅返回 JSON 对象，唯一字段 order 为全部行动 ID 的排列。",
                    user_prompt=json.dumps({
                        "objectives": task.business_objectives, "actions": candidates,
                        "entity_metrics": entity_metrics,
                    }, ensure_ascii=False),
                )
                order = payload.get("order")
                if (set(payload) != {"order"} or not isinstance(order, list)
                        or not all(isinstance(key, str) for key in order)
                        or len(order) != len(candidates) or set(order) != set(candidates)):
                    raise AgentOutputError("排序不得增删行动或修改约束")
        return planner.plan(task=task, diagnoses=diagnoses, action_order=order)

    def __init__(self, model: ChatModel, budget: BudgetTracker):
        self._model = model
        self._budget = budget

    async def plan(
        self,
        *,
        hypotheses: tuple[DiagnosisHypothesis, ...],
        approved_facts: tuple[Fact, ...],
        constraints: StrategyConstraints | None = None,
        allowed_tools: frozenset[str] = ALLOWED_TOOLS,
        assets: tuple[ContentVersion, ...] = (),
        historical_performance: dict[str, Any] | None = None,
    ) -> StrategyPlan:
        """总纲②接口：诊断假设 + 批准事实 → 排序行动计划。

        ``historical_performance`` 是可选的 JSON 摘要，只作为排序参考；
        没有它时不能虚构历史表现。
        """
        _validate_inputs(hypotheses=hypotheses, approved_facts=approved_facts)
        if constraints is None:
            constraints = StrategyConstraints()
        unknown_tools = set(allowed_tools) - set(ALLOWED_TOOLS)
        if unknown_tools:
            raise ValueError("allowed_tools 包含未知工具：" + ", ".join(sorted(unknown_tools)))

        user_prompt = (
            "诊断假设：\n"
            f"{_hypotheses_payload(hypotheses, allowed_tools)}\n\n"
            "已批准公开事实：\n"
            f"{_facts_payload(approved_facts)}\n\n"
            "可用资产摘要：\n"
            f"{json.dumps(_asset_summary(assets), ensure_ascii=False, indent=2)}\n\n"
            "预算与风险约束：\n"
            f"{constraints.model_dump_json(indent=2)}\n\n"
            f"本轮允许的工具：{', '.join(sorted(allowed_tools))}\n\n"
            "历史表现（可选）：\n"
            f"{json.dumps(historical_performance, ensure_ascii=False, indent=2) if historical_performance else '（无）'}"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            plan = StrategyPlan.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("策略规划结果字段不合规") from exc
        _validate_plan(
            plan,
            hypotheses=hypotheses,
            approved_facts=approved_facts,
            constraints=constraints,
            allowed_tools=allowed_tools,
        )
        return plan
