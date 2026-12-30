"""决策子 Agent（⑤）：复测结果与配对对比 → 保留/回滚/微调/换策略。

只根据结构化 `DecisionInput` 做判断。程序会强制禁止在不满足预注册阈值时
返回 adopt；不能换题、挑高分样本或自动宣布因果。
"""
from __future__ import annotations

from pydantic import ValidationError

from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.measurement.metrics.policy import METRICS, is_entity_metric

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
- rollback：实体效果退化、核验拒绝或成本超限时，建议人工回滚。
- refine：方向看似有信息，但证据不足、指标信号不一致，或失败主要来自
  回答器/测量环节 → 小步微调后再测，不宣称效果。
- switch_strategy：已有连续退化或证据指向内容策略方向错误 →
  建议更换策略方向。

硬性规则：
1. verification_results 中有 reject 时不得 adopt；有 review 时不得 adopt。
2. comparison_analysis.evidence_status != sufficient 时不得 adopt。
3. 按指标方向折算的改善量未超过 min_improvement_pp 时不得 adopt。错误率越低越好。
4. require_ci_excludes_zero=true 时，95% CI 包含 0 或缺少 CI 时不得 adopt。
5. n_pairs < min_pairs、candidate_cost_cny > max_cost_cny、
   回归题数 > max_regressed_queries 时不得 adopt。
6. failure_attribution 里 answerer_selection_failure 占比过半时，
   默认 refine：先修回答器或用真实 LLM 复验，不能把回答器失败当内容策略成功/失败。
7. consecutive_regressions >= 2 且证据指向策略无改善时，可考虑 switch_strategy。
8. 只能从程序允许的动作中选择。引用变化只解释来源，不能作为采纳、回滚或换策略的依据。
"""


def _adoption_blockers(data: DecisionInput) -> tuple[str, ...]:
    """程序化的 adopt 硬门槛；任何一条存在都禁止 adopt。"""
    ca = data.comparison_analysis
    th = data.business_thresholds
    blockers: list[str] = []
    if not is_entity_metric(ca.metric, ca.higher_is_better):
        blockers.append("主指标不属于注册的实体效果指标或方向错误")

    non_pass = [
        f"{item.query_id}:{item.status}"
        for item in data.verification_results
        if item.status != "pass"
    ]
    if not data.verification_results:
        blockers.append("缺少核验结果")
    if ca.protection_failures:
        blockers.append("保护指标未通过 " + ", ".join(ca.protection_failures))
    if ca.pair_coverage < 1:
        blockers.append("共同有效配对覆盖不完整")
    if non_pass:
        blockers.append("核验存在非 pass 结果：" + ", ".join(non_pass))
    if ca.evidence_status != "sufficient":
        blockers.append(f"比较证据状态为 {ca.evidence_status}，不能 adopt")
    if ca.mean_delta_pp is None:
        blockers.append("无可比样本，差值不可计算")
    elif ca.improvement_pp <= th.min_improvement_pp:
        blockers.append(
            f"mean_delta_pp={ca.mean_delta_pp:g}，改善 {ca.improvement_pp:g} 未超过阈值 {th.min_improvement_pp:g}"
        )
    if th.require_ci_excludes_zero:
        if ca.ci95_low_pp is None or ca.ci95_high_pp is None:
            blockers.append("要求 CI 排除 0，但未提供 95% CI")
        elif ca.ci_includes_zero:
            blockers.append(
                f"95% CI [{ca.ci95_low_pp:g}, {ca.ci95_high_pp:g}] 包含 0"
            )
        elif ca.improvement_interval[1] < 0:
            blockers.append("置信区间指向退化")
    if ca.n_pairs < th.min_pairs:
        blockers.append(f"n_pairs={ca.n_pairs} 少于 min_pairs={th.min_pairs}")
    if th.max_cost_cny is not None and data.candidate_cost_cny > th.max_cost_cny:
        blockers.append(
            f"candidate_cost_cny={data.candidate_cost_cny:g} 超过 max_cost_cny={th.max_cost_cny:g}"
        )
    if (
        th.max_regressed_queries is not None
        and max(ca.regressed_count, len(ca.regressed_query_ids)) > th.max_regressed_queries
    ):
        blockers.append(
            f"回归题数 {max(ca.regressed_count, len(ca.regressed_query_ids))} 超过上限 {th.max_regressed_queries}"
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


def _allowed_actions(data: DecisionInput, blockers: tuple[str, ...]) -> tuple[str, ...]:
    """独立判断每项处置的依据。未达到采纳条件本身不构成回滚理由。"""
    result = ["refine"]
    ca, th = data.comparison_analysis, data.business_thresholds
    if not blockers:
        result.append("adopt")
    if not is_entity_metric(ca.metric, ca.higher_is_better):
        return tuple(result)
    comparable = ca.n_pairs >= th.min_pairs and ca.pair_coverage == 1
    # 历史开发集的覆盖率比较只决定是否保留基线。实体复测还要求充分的共同证据。
    primary_decline = ca.improvement_pp is not None and ca.improvement_pp < 0
    if METRICS[ca.metric].primary_intents:
        comparable = comparable and ca.evidence_status == "sufficient"
        if th.require_ci_excludes_zero:
            primary_decline = primary_decline and ca.improvement_interval is not None and ca.improvement_interval[1] < 0
    regression = comparable and (
        primary_decline
        or any(is_entity_metric(key) for key in ca.protection_regressions)
    )
    rejected = any(item.status == "reject" for item in data.verification_results)
    over_budget = th.max_cost_cny is not None and data.candidate_cost_cny > th.max_cost_cny
    if regression or rejected or over_budget:
        result.append("rollback")
    if regression and ca.evidence_status == "sufficient" and data.consecutive_regressions >= 2:
        result.append("switch_strategy")
    return tuple(result)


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


def _validate_result(result: DecisionResult, allowed: tuple[str, ...]) -> None:
    if result.action not in allowed:
        raise AgentOutputError(f"缺少 {result.action} 的处置依据，仅允许 {', '.join(allowed)}")
    if result.action == "adopt" and not result.next_steps:
        raise AgentOutputError("adopt 决策必须给出至少一个 next_step")


class DecisionAgent:
    def __init__(self, model: ChatModel, budget: BudgetTracker):
        self._model = model
        self._budget = budget

    async def decide(self, decision_input: DecisionInput) -> DecisionResult:
        """总纲⑤接口：DecisionInput → 保留/回滚/微调/换策略。"""
        blockers = _adoption_blockers(decision_input)
        allowed = _allowed_actions(decision_input, blockers)
        if self._model is None:
            analysis = decision_input.comparison_analysis
            if "adopt" not in allowed:
                return DecisionResult(
                    action="refine", reason="。".join(blockers),
                    next_steps=("人工复核证据与策略，不自动发布或回滚",),
                )
            return DecisionResult(
                action="adopt",
                reason=f"{analysis.metric} 改善 {analysis.improvement_pp:g} 个百分点，满足冻结门槛",
                next_steps=("提交人工处置，仅作为本次沙箱比较的保留建议",),
            )
        blocker_text = (
            "；".join(blockers) if blockers else "（无硬性阻断，adopt 在数值上可行）"
        )
        user_prompt = (
            "DecisionInput：\n"
            f"{decision_input.model_dump_json(indent=2)}\n\n"
            f"程序化 adopt 硬门槛预检：{blocker_text}\n"
            f"允许的动作：{', '.join(allowed)}\n"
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
        _validate_result(result, allowed)
        return result
