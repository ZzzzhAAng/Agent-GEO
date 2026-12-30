"""项目预算修订、用量结算与企业派发剩余额度。"""
from __future__ import annotations

from datetime import datetime

from agentgeo.core import BudgetLimits

from .audit import append_event, apply_transition
from .contracts import (
    BudgetUsage, FrozenTaskPlan, MeasurementBudget, ProjectTaskState, TaskDocument, TaskPlan, TaskRecord,
)
from .state_machine import TERMINAL_STATES, TaskTransitionError


def remaining_limits(
    used: BudgetUsage, project: MeasurementBudget, entity: BudgetLimits,
) -> BudgetLimits | None:
    """取两份冻结限额的交集。超支时停止，恰好用完时仍可进行免费统计。"""
    costs = [limit for limit in (project.max_cost_cny, entity.max_cost_cny) if limit is not None]
    remaining = {
        "max_model_calls": min(project.max_model_calls, entity.max_model_calls) - used.model_calls,
        "max_tokens": min(project.max_tokens, entity.max_tokens) - used.total_tokens,
        "max_rounds": entity.max_rounds - used.rounds,
        "max_tool_calls": entity.max_tool_calls - used.tool_calls,
        "max_cost_cny": min(costs) - used.cost_cny if costs else None,
    }
    if used.web_searches > project.max_web_searches or any(
        value is not None and value < 0 for value in remaining.values()
    ):
        return None
    # 计划初始额度必须为正，运行中的可用余额允许为零。
    return entity.model_copy(update=remaining)


def amend_budget(
    document: TaskDocument,
    *,
    budget: MeasurementBudget,
    actor: str,
    reason: str,
    at: datetime,
    expected_plan_sha256: str | None = None,
) -> TaskDocument:
    """在进入 measuring 前按审计记录修订资源限额，保留旧哈希。"""
    if document.task.plan.plan.entity_scope_sha256 and document.task.state != ProjectTaskState.DRAFT:
        raise TaskTransitionError("企业任务获批后不能修改冻结预算")
    if document.task.state not in {
        ProjectTaskState.DRAFT,
        ProjectTaskState.APPROVED,
        ProjectTaskState.ANALYZED,
    }:
        raise TaskTransitionError(
            "只能在 draft、approved 或 analyzed 状态修订预算"
        )
    if not actor.strip() or not reason.strip():
        raise ValueError("预算修订必须提供 actor 和 reason")
    if (
        expected_plan_sha256 is not None
        and expected_plan_sha256 != document.task.plan.plan_sha256
    ):
        raise TaskTransitionError("任务计划哈希已变化，拒绝预算修订")
    old_plan = document.task.plan.plan
    old_sha = document.task.plan.plan_sha256
    try:
        next_version = str(int(old_plan.plan_version) + 1)
    except ValueError:
        next_version = old_plan.plan_version + "-budget"
    new_plan = TaskPlan.model_validate(
        {
            **old_plan.model_dump(),
            "plan_version": next_version,
            "budget": budget.model_dump(mode="json"),
        }
    )
    new_frozen = FrozenTaskPlan.freeze(new_plan, frozen_at=at)
    task = TaskRecord(
        **{
            **document.task.model_dump(),
            "plan": new_frozen,
            "updated_at": at,
        }
    )
    return append_event(
        document,
        actor=actor,
        action="budget_amended",
        from_state=document.task.state,
        to_state=document.task.state,
        at=at,
        note=reason,
        details={
            "old_plan_sha256": old_sha,
            "new_plan_sha256": new_frozen.plan_sha256,
            "old_max_tokens": str(old_plan.budget.max_tokens),
            "new_max_tokens": str(budget.max_tokens),
            "old_max_web_searches": str(old_plan.budget.max_web_searches),
            "new_max_web_searches": str(budget.max_web_searches),
        },
        task=task,
    )


def record_usage(
    document: TaskDocument, delta: BudgetUsage, *, actor: str, at: datetime, note: str = "",
) -> TaskDocument:
    current = document.task.state
    if current in TERMINAL_STATES or current == ProjectTaskState.PAUSED:
        raise TaskTransitionError(f"当前状态 {current.value} 不接受新增用量")
    if not actor.strip():
        raise ValueError("actor 不能为空")
    usage = document.task.usage.add(delta)
    exceeded = usage.exceeds(document.task.plan.plan.budget)
    return apply_transition(
        document,
        target=ProjectTaskState.BUDGET_EXHAUSTED if exceeded else current,
        actor=actor,
        at=at,
        action="budget_exhausted" if exceeded else "usage_recorded",
        note=note or ("用量超过冻结预算，停止派发" if exceeded else ""),
        details={
            "model_calls": str(usage.model_calls),
            "prompt_tokens": str(usage.prompt_tokens),
            "unclassified_tokens": str(usage.unclassified_tokens),
            "completion_tokens": str(usage.completion_tokens),
            "web_searches": str(usage.web_searches),
            "cost_cny": str(usage.cost_cny),
        },
        usage=usage,
    )
