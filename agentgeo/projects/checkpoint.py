"""按派发序号合并企业阶段产物、用量和并发控制指令。"""
from __future__ import annotations

from datetime import datetime

from agentgeo.core import BudgetLimits, sha256_text

from .accounting import remaining_limits
from .audit import apply_transition
from .contracts import BudgetUsage, ProjectTaskState as State, TaskDocument
from .state_machine import PAUSABLE_STATES, TERMINAL_STATES, TaskTransitionError, can_transition


def _check_sequence(document: TaskDocument, sequence: int) -> None:
    scope = document.artifacts.get("scope")
    if not scope or sha256_text(scope) != document.task.plan.plan.entity_scope_sha256:
        raise TaskTransitionError("任务没有匹配的已冻结实体范围")
    events = document.events
    if sequence == len(events):
        return
    # 只有已派发的调用可以跨越暂停、恢复和取消指令交回结果。
    if not (
        0 < sequence < len(events)
        and events[sequence - 1].action == "dispatch_started"
        and all(event.action in {"paused", "resumed", "cancelled"} for event in events[sequence:])
    ):
        raise TaskTransitionError("任务范围或检查点已变化")


def _check_target(
    current: State, target: State, action: str, artifacts: dict[str, str], channel_verified: bool,
) -> None:
    if current == target == State.REPORTED and action == "rollback_verified" and set(artifacts) == {"rollback"}:
        return
    if current in TERMINAL_STATES or current in {State.PAUSED, State.DRAFT}:
        raise TaskTransitionError("当前状态不能执行任务")
    if target != current and not can_transition(current, target) and target not in {
        State.BLOCKED, State.BUDGET_EXHAUSTED,
    }:
        raise TaskTransitionError(f"无效企业任务转换 {current.value} -> {target.value}")
    if target == State.MEASURING and not channel_verified:
        raise TaskTransitionError("渠道尚未验证")


def apply_checkpoint(
    document: TaskDocument, *, sequence: int, target: State, action: str, actor: str,
    at: datetime, entity_limits: BudgetLimits, artifacts: dict[str, str] | None = None,
    details: dict[str, str] | None = None, usage: BudgetUsage | None = None,
) -> TaskDocument:
    """调用方在同一事务中读取最新档案并持久化返回值。"""
    _check_sequence(document, sequence)
    in_flight = sequence < len(document.events)
    current = document.task.state
    total = document.task.usage.add(usage or BudgetUsage())
    if in_flight and current == State.CANCELLED:
        return apply_transition(
            document, target=current, actor=actor, at=at, action="cancelled_dispatch_accounted",
            details=details, usage=total,
        )
    paused = in_flight and current == State.PAUSED
    if paused:
        current = document.task.paused_from_state
    artifacts = artifacts or {}
    _check_target(current, target, action, artifacts, document.task.channel_verified)
    if artifacts.keys() & document.artifacts.keys():
        raise TaskTransitionError("不能覆盖历史产物")
    if remaining_limits(total, document.task.plan.plan.budget, entity_limits) is None:
        target = State.BUDGET_EXHAUSTED
    if target == State.BUDGET_EXHAUSTED:
        # 已付费的输入必须可追溯，但超额结果不得被业务流程继续消费。
        artifacts = {f"restricted/audit/{key}": value for key, value in artifacts.items()}
        if artifacts.keys() & document.artifacts.keys():
            raise TaskTransitionError("不能覆盖历史核账记录")
    paused_from = None
    if paused and target in PAUSABLE_STATES:
        paused_from, target = target, State.PAUSED
    return apply_transition(
        document.model_copy(update={"artifacts": {**document.artifacts, **artifacts}}),
        target=target, actor=actor, action=action, at=at, usage=total,
        paused_from_state=paused_from, details={**(details or {}), "refs": ",".join(artifacts)},
    )
