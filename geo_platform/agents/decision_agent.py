"""决策子 Agent（⑤）：复测结果与配对对比 → 保留/回滚/微调/换策略。

只根据结构化 `DecisionInput` 做判断。程序会强制禁止在不满足预注册阈值时
返回 adopt；不能换题、挑高分样本或自动宣布因果。
"""
from __future__ import annotations

import json

from pydantic import ValidationError

from geo_platform.llm import BudgetTracker, ChatModel

from .base import AgentOutputError, invoke_json
from .contracts import (
    DecisionInput,
    DecisionResult,
)


SYSTEM_PROMPT = """你是企业 GEO 的决策子 Agent（⑤）。

你只根据用户消息中的 DecisionInput 做判断。不能换题、不能挑高分样本、
不能把相关性说成因果，也不能虚构未提供的统计数字。

只输出一个 JSON 对象：
{
  "action": "adopt | rollback | refine | switch_strategy",
  "reason": "决策理由，必须引用具体指标/阈值/核验结果",
  "next_steps": ["具体下一步"],
  "risk_flags": ["风险提示"]
}

四个动作的定义：
- adopt：候选达到预注册阈值，95% CI 排除 0（若要求）、样本量足够、
  无核验拦截、成本在预算内 → 可以保留候选并进入下一轮。
- rollback：候选没有达到阈值，或出现核验拦截，或成本超限 →
  回滚到基线（保留上一版本）。
- refine：方向看似有信息，但证据不足、指标信号不一致，或失败主要来自
  回答器/测量环节 → 小步微调后再测，不宣称效果。
- switch_strategy：已有连续退化或证据指向内容策略方向错误 →
  建议更换策略方向。

硬性规则：
1. verification_results 中有 reject 时不得 adopt；有 review 时不得 adopt。
2. comparison_analysis.evidence_status != sufficient 时不得 adopt。
3. mean_delta_pp <= min_improvement_pp 时不得 adopt。
4. require_ci_excludes_zero=true 时，95% CI 包含 0 或缺少 CI 时不得 adopt。
5. n_pairs < min_pairs、candidate_cost_cny > max_cost_cny、
   回归题数 > max_regressed_queries 时不得 adopt。
6. failure_attribution 里 answerer_selection_failure 占比过半时，
   默认 refine：先修回答器或用真实 LLM 复验，不能把回答器失败当内容策略成功/失败。
7. consecutive_regressions >= 2 且证据指向策略无改善时，可考虑 switch_strategy。
8. “不晋级”写 rollback 或 refine，不要写成 adopt；不得声称因果。
"""


def _adoption_blockers(data: DecisionInput) -> tuple[str, ...]:
    """程序化的 adopt 硬门槛；任何一条存在都禁止 adopt。"""
    ca = data.comparison_analysis
    th = data.business_thresholds
    blockers: list[str] = []

    non_pass = [
        f"{item.query_id}:{item.status}"
        for item in data.verification_results
        if item.status != "pass"
    ]
    if non_pass:
        blockers.append("核验存在非 pass 结果：" + ", ".join(non_pass))
    if ca.evidence_status != "sufficient":
        blockers.append(f"比较证据状态为 {ca.evidence_status}，不能 adopt")
    if ca.mean_delta_pp <= th.min_improvement_pp:
        blockers.append(
            f"mean_delta_pp={ca.mean_delta_pp:g} 未超过阈值 {th.min_improvement_pp:g}"
        )
    if th.require_ci_excludes_zero:
        if ca.ci95_low_pp is None or ca.ci95_high_pp is None:
            blockers.append("要求 CI 排除 0，但未提供 95% CI")
        elif ca.ci_includes_zero:
            blockers.append(
                f"95% CI [{ca.ci95_low_pp:g}, {ca.ci95_high_pp:g}] 包含 0"
            )
    if ca.n_pairs < th.min_pairs:
        blockers.append(f"n_pairs={ca.n_pairs} 少于 min_pairs={th.min_pairs}")
    if th.max_cost_cny is not None and data.candidate_cost_cny > th.max_cost_cny:
        blockers.append(
            f"candidate_cost_cny={data.candidate_cost_cny:g} 超过 max_cost_cny={th.max_cost_cny:g}"
        )
    if (
        th.max_regressed_queries is not None
        and len(ca.regressed_query_ids) > th.max_regressed_queries
    ):
        blockers.append(
            f"回归题数 {len(ca.regressed_query_ids)} 超过上限 {th.max_regressed_queries}"
        )
    total_failures = sum(item.count for item in data.failure_attribution)
    answerer_failures = sum(
        item.count
        for item in data.failure_attribution
        if item.category == "answerer_selection_failure"
    )
    if total_failures and answerer_failures / total_failures > 0.5:
        blockers.append(
            f"失败归因中 answerer_selection_failure={answerer_failures}/{total_failures} 过半，先修回答器"
        )
    return tuple(blockers)


def _failure_hint(data: DecisionInput) -> str:
    total = sum(item.count for item in data.failure_attribution)
    if total == 0:
        return "（未提供失败归因）"
    answerer = sum(
        item.count
        for item in data.failure_attribution
        if item.category == "answerer_selection_failure"
    )
    return f"answerer_selection_failure={answerer}/{total}（{answerer / total:.0%}）"


def _validate_result(result: DecisionResult, data: DecisionInput) -> None:
    blockers = _adoption_blockers(data)
    if result.action == "adopt":
        if blockers:
            raise AgentOutputError(
                "决策不满足 adopt 硬性条件：" + "；".join(blockers)
            )
        if not result.next_steps:
            raise AgentOutputError("adopt 决策必须给出至少一个 next_step")
    if result.action != "adopt" and result.action not in {
        "rollback",
        "refine",
        "switch_strategy",
    }:
        raise AgentOutputError("未知决策动作")


class DecisionAgent:
    def __init__(self, model: ChatModel, budget: BudgetTracker):
        self._model = model
        self._budget = budget

    async def decide(self, decision_input: DecisionInput) -> DecisionResult:
        """总纲⑤接口：DecisionInput → 保留/回滚/微调/换策略。"""
        blockers = _adoption_blockers(decision_input)
        blocker_text = (
            "；".join(blockers) if blockers else "（无硬性阻断，adopt 在数值上可行）"
        )
        user_prompt = (
            "DecisionInput：\n"
            f"{decision_input.model_dump_json(indent=2)}\n\n"
            f"程序化 adopt 硬门槛预检：{blocker_text}\n"
            f"失败归因：{_failure_hint(decision_input)}\n"
            "请按 system prompt 的规则选择 action，并在 reason 中引用具体数字。"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            result = DecisionResult.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("决策结果字段不合规") from exc
        _validate_result(result, decision_input)
        return result
