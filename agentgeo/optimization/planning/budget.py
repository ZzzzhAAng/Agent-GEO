"""冻结行动估算与预算裁剪。"""
from __future__ import annotations

from decimal import Decimal

from agentgeo.optimization.planning.contracts import (
    ActionBudgetCap,
    DeferralReason,
    DeferredGap,
    PlanActionType,
)


DEFAULT_ACTION_BUDGETS: dict[PlanActionType, ActionBudgetCap] = {
    PlanActionType.COLLECT_EVIDENCE: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=0,
        max_model_calls=1,
        max_tokens=1_500,
        max_cost_cny=None,
    ),
    PlanActionType.EDIT_EXISTING_ASSET: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_tokens=12_000,
        max_cost_cny=None,
    ),
    PlanActionType.CREATE_ASSET: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_tokens=7_000,
        max_cost_cny=None,
    ),
    PlanActionType.EXTERNAL_CORRECTION: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=1,
        max_model_calls=1,
        max_tokens=2_000,
        max_cost_cny=None,
    ),
    PlanActionType.OBSERVE: ActionBudgetCap(
        max_rounds=0,
        max_tool_calls=0,
        max_model_calls=0,
        max_tokens=0,
        max_cost_cny=Decimal("0"),
    ),
}


def defer(deferred, gap, reason, note):
    deferred[gap.gap_id] = DeferredGap(
        gap_id=gap.gap_id, query_id=gap.query_id, fact_ids=gap.fact_ids,
        reason=reason, note=note,
    )


def allocate_budget(ranked, estimates, limits):
    """按优先次序逐项试算。暂缓的行动不占用额度。"""
    deferred = {}
    used_rounds = used_tools = used_calls = used_tokens = 0
    used_cost = Decimal("0")
    all_costs_known = True
    accepted: list[dict] = []
    for item in ranked:
        estimate = item.get("estimate", estimates[item["action_type"]])
        gaps = item["gaps"]
        if (
            limits.max_cost_cny is not None
            and estimate.max_cost_cny is None
        ):
            for gap in gaps:
                defer(
                    deferred, gap,
                    DeferralReason.COST_UNAVAILABLE,
                    "任务设置了金额上限，但该行动没有可用费用估算。",
                )
            continue
        if (
            used_rounds + estimate.max_rounds > limits.max_rounds
            or used_tools + estimate.max_tool_calls > limits.max_tool_calls
            or used_calls + estimate.max_model_calls
            > limits.max_model_calls
            or used_tokens + estimate.max_tokens > limits.max_tokens
            or (
                limits.max_cost_cny is not None
                and used_cost + (estimate.max_cost_cny or Decimal("0"))
                > limits.max_cost_cny
            )
        ):
            for gap in gaps:
                defer(
                    deferred, gap,
                    DeferralReason.INSUFFICIENT_BUDGET,
                    "剩余预算不足，保留差距但不派发该行动。",
                )
            continue
        used_rounds += estimate.max_rounds
        used_tools += estimate.max_tool_calls
        used_calls += estimate.max_model_calls
        used_tokens += estimate.max_tokens
        if estimate.max_cost_cny is None:
            all_costs_known = False
        else:
            used_cost += estimate.max_cost_cny
        accepted.append({**item, "estimate": estimate})
    committed_cost = used_cost if all_costs_known else None
    committed = ActionBudgetCap(
        max_rounds=used_rounds,
        max_tool_calls=used_tools,
        max_model_calls=used_calls,
        max_tokens=used_tokens,
        max_cost_cny=committed_cost,
    )
    return accepted, committed, deferred
