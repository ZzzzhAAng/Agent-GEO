"""工具选择、模型编辑和逐行动补丁适配。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from pydantic import ValidationError

from agentgeo.core import BudgetLimits, ContentVersion, Fact, QueryItem
from agentgeo.core.protocols import FACT_MODEL_TOOLS
from agentgeo.knowledge import InformationAsset
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.optimization.execution.contracts import PatchGenerationError, PatchProposal, ResourceUsage
from agentgeo.optimization.execution.edit_asset import model_edit_inputs
from agentgeo.optimization.planning.contracts import PlanAction

from ..base import AgentOutputError, check_page_facts, invoke_json
from ..contracts import ActionPlan, DiagnosisDecision, ToolDecision
from ..tool_execution import ToolExecutorPort


SYSTEM_PROMPT = """你是企业 GEO 的内容优化子 Agent。

根据用户问题、诊断、当前页面和已批准事实，选择一个允许的工具。你不能直接写最终替换文案，
只能选择工具和事实 ID；程序会把批准事实原文转换成工具参数。

只输出一个 JSON 对象：
{
  "tool_name": "本轮允许的工具名",
  "target_chunk_index": 0,
  "fact_ids": ["事实 ID"],
  "reasoning": "选择依据"
}

规则：
1. tool_name 必须来自本轮允许的工具。
2. 当前文档作为单个内容块处理，target_chunk_index 只能是 0。
3. entity_injection 和 bluf_optimization 必须选择至少一个诊断指定的事实 ID；
   只能从诊断的 required_fact_ids 中选择，不能选择其他事实。
4. structure_optimization 只调整排版，fact_ids 必须为空。
5. 依据诊断澄清适用范围或前置答案，不能根据提问添加未批准的信息。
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
                "value": fact.display_value,
                "conditions": list(fact.conditions),
                "applies_to_version": fact.applies_to_version,
            }
            for fact in facts
        ],
        ensure_ascii=False,
        indent=2,
    )


class ModelEditor:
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
        self._tool_llm = tool_llm
        if tool_llm is None and model is not None:
            from agentgeo.llm import PlatformChatLLM

            self._tool_llm = PlatformChatLLM(model, budget=budget, role="optimization_tool")
        self._tool_executor = tool_executor

    async def generate_from_plan(
        self,
        *,
        action_plan: ActionPlan,
        query: QueryItem,
        current_version: ContentVersion,
        approved_facts: tuple[Fact, ...],
        revision_context: str = "",
    ) -> OptimizationAttempt:
        """工具已选定时直接执行，禁止再次选择工具或替换事实。"""
        if action_plan.query_id != query.query_id:
            raise ValueError("行动计划不属于当前问题")
        check_page_facts(current_version, approved_facts)
        decision = ToolDecision(
            tool_name=action_plan.selected_tool, target_chunk_index=0,
            fact_ids=action_plan.fact_ids, reasoning=action_plan.target_gap,
        )
        return await self._apply_tool(
            decision, current_version, approved_facts, action_plan.target_gap,
            frozenset({action_plan.selected_tool}), revision_context,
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
        check_page_facts(current_version, approved_facts)
        allowed_tools = diagnosis.eligible_tools(allowed_tools)
        if not allowed_tools:
            raise AgentOutputError("当前诊断没有可用的获授权工具")
        relevant = tuple(f for f in approved_facts if f.fact_id in diagnosis.required_fact_ids)
        if len(relevant) != len(diagnosis.required_fact_ids):
            raise AgentOutputError("诊断引用了不存在的批准事实")
        user_prompt = (
            f"用户问题：{query.text}\n\n"
            f"诊断：{diagnosis.model_dump_json(indent=2)}\n\n"
            f"当前页面 HTML：\n{current_version.html[:8000]}\n\n"
            f"本轮允许工具：{', '.join(sorted(allowed_tools))}\n\n"
            f"已批准事实：\n{_facts_payload(relevant)}"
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
        return await self._apply_tool(
            decision, current_version, relevant, diagnosis.key_deficiency,
            allowed_tools,
        )

    async def _apply_tool(
        self, decision: ToolDecision, current_version: ContentVersion,
        approved_facts: tuple[Fact, ...], deficiency: str,
        allowed_tools: frozenset[str], revision_context: str = "",
    ) -> OptimizationAttempt:
        facts_by_id = {fact.fact_id: fact for fact in approved_facts}
        if decision.tool_name not in allowed_tools:
            raise AgentOutputError(f"工具不在本轮白名单：{decision.tool_name}")
        if decision.target_chunk_index != 0:
            raise AgentOutputError("当前文档只有一个内容块，目标索引必须为 0")
        unknown = set(decision.fact_ids) - set(facts_by_id)
        if unknown:
            raise AgentOutputError("工具决策引用了不存在的批准事实")

        selected_facts = tuple(facts_by_id[fact_id] for fact_id in decision.fact_ids)
        statements = "；".join(fact.statement() for fact in selected_facts)
        tool_arguments: dict[str, str] = {}
        if decision.tool_name == "entity_injection":
            tool_arguments["missing_entities"] = statements
        elif decision.tool_name == "bluf_optimization":
            tool_arguments["key_takeaway"] = statements

        from agentgeo.tools.llm import use_llm_override

        if self._tool_executor is None:
            from agentgeo.tools.executor import ToolExecutor

            self._tool_executor = ToolExecutor()
        with use_llm_override(self._tool_llm):
            modified_html, key_changes = await self._tool_executor.execute_tool_async(
                tool_name=decision.tool_name,
                tool_arguments=tool_arguments,
                target_content=current_version.html,
                context_before="",
                context_after="",
                # 工具将 previous_modifications 视为必须保留的内容。退回稿只能作为修订依据。
                core_idea=deficiency + ("\n" + revision_context if revision_context else ""),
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


class ModelPatchGenerator:
    """按行动额度调用编辑工具，保留实际用量与修订反馈。"""

    generator_version = "entity-optimization-agent-v1"

    def __init__(
        self,
        model: ChatModel,
        *,
        allowed_tools: frozenset[str] | None = None,
        agent_factory: Callable[..., Any] | None = None,
        tool_executor: ToolExecutorPort | None = None,
        budget: BudgetTracker | None = None,
        revisions: Mapping[str, dict] | None = None,
    ):
        self._revisions = revisions or {}
        self._model = model
        self._budget = budget
        self._allowed_tools = allowed_tools if allowed_tools is not None else FACT_MODEL_TOOLS
        self._agent_factory = agent_factory
        self._tool_executor = tool_executor

    @property
    def edit_tool(self):
        return next(iter(self._allowed_tools)) if len(self._allowed_tools) == 1 else None

    @property
    def model_id(self) -> str | None:
        return getattr(self._model, "model", None)

    @staticmethod
    def _query_for_action(task, action: PlanAction) -> QueryItem:
        for query_id in action.query_ids:
            for cluster in task.intent_clusters:
                for query in cluster.queries:
                    if query.query_id == query_id:
                        return query
        return QueryItem(query_id=action.query_ids[0], text=action.title)

    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal:
        if not facts:
            raise PatchGenerationError("没有可写入的批准事实")
        task, asset = model_edit_inputs(task, action, asset, facts, self.model_id)
        cap = action.budget_cap
        if (
            cap.max_rounds < 1
            or cap.max_tool_calls < 1
            or cap.max_model_calls < 1
            or cap.max_tokens < 1
        ):
            raise PatchGenerationError("行动预算不足以执行一次受控编辑")
        limits = BudgetLimits(
            max_rounds=min(3, cap.max_rounds),
            max_tool_calls=min(6, cap.max_tool_calls),
            max_model_calls=cap.max_model_calls,
            max_tokens=cap.max_tokens,
            max_cost_cny=cap.max_cost_cny,
        )
        if not self._allowed_tools:
            raise PatchGenerationError("没有可用编辑工具")
        tracker = self._budget or BudgetTracker(limits)
        before = tracker.snapshot()

        def used():
            current = tracker.snapshot()
            return ResourceUsage(**{
                key: getattr(current, key) - getattr(before, key)
                for key in ResourceUsage.model_fields
            })

        diagnosis = DiagnosisDecision(
            action="edit",
            root_cause="ENTITY_FACT_CORRECTION",
            explanation=action.rationale,
            key_deficiency=action.title,
            evidence="T05 行动与差距证据",
            required_fact_ids=action.fact_ids,
            severity="high" if action.critical else "medium",
        )
        current = ContentVersion.create(
            version_id=asset.active_version.version_id,
            entity_id=facts[0].entity_id,
            version_number=0,
            html=asset.active_version.content,
            created_at=datetime.now(timezone.utc),
        )
        try:
            agent = (
                self._agent_factory(model=self._model, budget=tracker)
                if self._agent_factory is not None
                else ModelEditor(
                    self._model, tracker, tool_executor=self._tool_executor
                )
            )
            tracker.consume_round()
            tracker.consume_tool_call()
            query = self._query_for_action(task, action)
            with tracker.task_limits(cap.max_model_calls, cap.max_tokens):
                if len(self._allowed_tools) == 1:
                    revision = self._revisions.get(asset.asset_id)
                    context = ("以原始资产为基版修订，只使用已批准事实。以下已拒绝的内容和问题仅供核对。\n"
                               + json.dumps(revision, ensure_ascii=False)) if revision else ""
                    attempt = await agent.generate_from_plan(
                        action_plan=ActionPlan(
                            plan_id=action.action_id, query_id=query.query_id,
                            selected_tool=next(iter(self._allowed_tools)),
                            target_gap=f"{task.snapshot.entity(facts[0].entity_id).canonical_name}：{action.title}",
                            fact_ids=action.fact_ids,
                        ),
                        query=query, current_version=current, approved_facts=tuple(facts),
                        revision_context=context,
                    )
                else:
                    attempt = await agent.optimize(
                        query=query, current_version=current, diagnosis=diagnosis,
                        approved_facts=tuple(facts), allowed_tools=self._allowed_tools,
                    )
        except Exception as exc:
            usage = used()
            raise PatchGenerationError(
                f"现有编辑能力执行失败：{type(exc).__name__}: {exc}",
                usage=usage,
            ) from exc
        usage = used()
        if not attempt.facts:
            raise PatchGenerationError(
                "生成补丁没有使用批准事实", usage=usage
            )
        summary = "；".join(
            part
            for part in (
                attempt.decision.reasoning,
                *attempt.key_changes,
            )
            if part
        )
        return PatchProposal(
            content=attempt.candidate_html,
            summary=summary or f"基于批准事实修改：{action.title}",
            fact_ids=tuple(fact.fact_id for fact in attempt.facts),
            generator_version=self.generator_version,
            usage=usage,
        )
