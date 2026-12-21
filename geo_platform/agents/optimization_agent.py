"""内容优化子 Agent：模型选工具和事实 ID，程序解析并执行工具。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from geo_platform.core import ContentVersion, Fact, QueryItem
from geo_platform.llm import (
    BudgetTracker,
    ChatModel,
    PlatformChatLLM,
)
from geo_platform.tools.executor import ToolExecutor
from geo_platform.tools.llm import use_llm_override

from .base import AgentOutputError, invoke_json
from .contracts import ActionPlan, DiagnosisDecision, ToolDecision
from .tool_execution import ToolExecutorPort


SYSTEM_PROMPT = """你是企业 GEO 的内容优化子 Agent。

根据用户问题、诊断、当前页面和已批准事实，选择一个允许的工具。你不能直接写最终替换文案，
只能选择工具和事实 ID；程序会把批准事实原文转换成工具参数。

只输出一个 JSON 对象：
{
  "tool_name": "entity_injection | bluf_optimization | structure_optimization | data_serialization | intent_realignment",
  "target_chunk_index": 0,
  "fact_ids": ["事实 ID"],
  "reasoning": "选择依据"
}

规则：
1. tool_name 必须来自本轮允许的工具。
2. 当前文档作为单个内容块处理，target_chunk_index 只能是 0。
3. entity_injection 和 bluf_optimization 必须选择至少一个诊断指定的事实 ID；
   只能从诊断的 required_fact_ids 中选择，不能选择其他事实。
4. structure_optimization、data_serialization、intent_realignment 不接收事实内容，fact_ids 必须为空。
5. BURIED_ANSWER 优先考虑 bluf_optimization；STRUCTURAL_WEAKNESS 优先考虑 structure_optimization；
   重复参数或数值适合表格化时考虑 data_serialization；语义与问题不对齐时考虑 intent_realignment；
   缺少批准事实时考虑 entity_injection。
6. 不要选择会补充未批准产品信息的工具或事实。
"""


@dataclass(frozen=True)
class OptimizationAttempt:
    decision: ToolDecision
    candidate_html: str
    key_changes: tuple[str, ...]
    facts: tuple[Fact, ...]


def _facts_payload(facts: tuple[Fact, ...]) -> str:
    return json.dumps(
        [
            {
                "fact_id": fact.fact_id,
                "attribute": fact.attribute,
                "value": fact.value,
                "conditions": list(fact.conditions),
                "applies_to_version": fact.applies_to_version,
            }
            for fact in facts
        ],
        ensure_ascii=False,
        indent=2,
    )


def _fact_statement(fact: Fact) -> str:
    statement = f"{fact.attribute}：{fact.value}"
    if fact.conditions:
        statement += "（" + "；".join(fact.conditions) + "）"
    return statement


class OptimizationAgent:
    def __init__(
        self,
        model: ChatModel,
        budget: BudgetTracker,
        *,
        tool_llm: Any | None = None,
        tool_executor: ToolExecutorPort | None = None,
    ):
        self._model = model
        self._budget = budget
        self._tool_llm = tool_llm or PlatformChatLLM(
            model, budget=budget, role="optimization_tool"
        )
        self._tool_executor: ToolExecutorPort = tool_executor or ToolExecutor()

    async def generate_from_plan(
        self,
        *,
        action_plan: ActionPlan,
        query: QueryItem,
        current_version: ContentVersion,
        approved_facts: tuple[Fact, ...],
    ) -> OptimizationAttempt:
        """总纲③接口：行动计划 + 批准事实 + 原资产版本 → 补丁候选。

        行动计划由策略规划 Agent 或人工规则给出；这里把它转成内容生成
        Agent 需要的诊断输入，再走同一条生成与校验路径。
        """
        if action_plan.query_id != query.query_id:
            raise ValueError("行动计划不属于当前问题")
        severity = {
            "high": "high",
            "medium": "medium",
            "low": "low",
        }[action_plan.priority]
        explanation = (
            f"行动计划 {action_plan.plan_id} 选用 {action_plan.selected_tool}："
            f"{action_plan.target_gap}"
        )
        if action_plan.expected_metrics:
            explanation += "；预期指标：" + "、".join(action_plan.expected_metrics)
        diagnosis = DiagnosisDecision(
            action="edit",
            root_cause="ACTION_PLAN",
            explanation=explanation,
            key_deficiency=action_plan.target_gap,
            required_fact_ids=action_plan.fact_ids,
            severity=severity,
        )
        return await self.optimize(
            query=query,
            current_version=current_version,
            diagnosis=diagnosis,
            approved_facts=approved_facts,
            allowed_tools=frozenset({action_plan.selected_tool}),
        )

    async def optimize(
        self,
        *,
        query: QueryItem,
        current_version: ContentVersion,
        diagnosis: DiagnosisDecision,
        approved_facts: tuple[Fact, ...],
        allowed_tools: frozenset[str],
    ) -> OptimizationAttempt:
        if diagnosis.action != "edit":
            raise AgentOutputError("只有 edit 诊断可以进入优化")
        facts_by_id = {fact.fact_id: fact for fact in approved_facts}
        required_ids = set(diagnosis.required_fact_ids)
        user_prompt = (
            f"用户问题：{query.text}\n\n"
            f"诊断：{diagnosis.model_dump_json(indent=2)}\n\n"
            f"当前页面 HTML：\n{current_version.html[:8000]}\n\n"
            f"本轮允许工具：{', '.join(sorted(allowed_tools))}\n\n"
            f"已批准事实：\n{_facts_payload(approved_facts)}"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            decision = ToolDecision.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("工具决策字段不合规") from exc
        if decision.tool_name not in allowed_tools:
            raise AgentOutputError(f"工具不在本轮白名单：{decision.tool_name}")
        if decision.target_chunk_index != 0:
            raise AgentOutputError("当前文档只有一个内容块，目标索引必须为 0")
        unknown = set(decision.fact_ids) - set(facts_by_id)
        if unknown:
            raise AgentOutputError("工具决策引用了不存在的批准事实")
        needs_facts = decision.tool_name in {
            "entity_injection",
            "bluf_optimization",
        }
        if needs_facts:
            if not decision.fact_ids:
                raise AgentOutputError("该工具必须选择至少一个批准事实")
            if not set(decision.fact_ids) <= required_ids:
                raise AgentOutputError("该工具只能使用诊断指定的批准事实")
        elif decision.fact_ids:
            raise AgentOutputError("该工具不接收事实参数，fact_ids 必须为空")

        selected_facts = tuple(facts_by_id[fact_id] for fact_id in decision.fact_ids)
        statements = "；".join(_fact_statement(fact) for fact in selected_facts)
        tool_arguments: dict[str, str] = {}
        if decision.tool_name == "entity_injection":
            tool_arguments["missing_entities"] = statements
        elif decision.tool_name == "bluf_optimization":
            tool_arguments["key_takeaway"] = statements
        elif decision.tool_name == "intent_realignment":
            tool_arguments["user_query"] = query.text

        with use_llm_override(self._tool_llm):
            modified_html, key_changes = await self._tool_executor.execute_tool_async(
                tool_name=decision.tool_name,
                tool_arguments=tool_arguments,
                target_content=current_version.html,
                context_before="",
                context_after="",
                core_idea=diagnosis.key_deficiency,
                previous_modifications="",
            )
        if not modified_html.strip():
            raise AgentOutputError("工具没有返回可用 HTML")
        return OptimizationAttempt(
            decision=decision,
            candidate_html=modified_html,
            key_changes=tuple(key_changes),
            facts=selected_facts,
        )
