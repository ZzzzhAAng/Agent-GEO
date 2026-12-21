"""M4 项目任务服务。

所有状态变化写审计；计划冻结后不可变更。开发侧视图只返回开发题，
隐藏验证题留在计划中，不进入优化上下文。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from geo_platform.core import sha256_text

from .contracts import (
    AuditEvent,
    BudgetUsage,
    DevelopmentTaskView,
    FrozenTaskPlan,
    ProjectTaskState,
    TaskDocument,
    TaskPlan,
    TaskRecord,
    VisibilityQueryPlan,
    MeasurementBudget,
)
from .state_machine import (
    CORE_TRANSITIONS,
    PAUSABLE_STATES,
    TERMINAL_STATES,
    can_transition,
)
from .store import ProjectTaskStore


class TaskTransitionError(ValueError):
    pass


class TaskBudgetExceeded(TaskTransitionError):
    pass


def _utc(value: datetime | None) -> datetime:
    now = value or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return now


class ProjectTaskService:
    def __init__(self, store: ProjectTaskStore):
        self.store = store

    def _append(
        self,
        document: TaskDocument,
        *,
        actor: str,
        action: str,
        from_state: ProjectTaskState | None,
        to_state: ProjectTaskState,
        at: datetime,
        note: str = "",
        details: dict[str, str] | None = None,
        task: TaskRecord | None = None,
    ) -> TaskDocument:
        sequence = len(document.events) + 1
        event_id = "evt-" + sha256_text(
            f"{document.task.task_id}:{sequence}:{action}:{at.isoformat()}"
        )[:16]
        event = AuditEvent(
            sequence=sequence,
            event_id=event_id,
            at=at,
            actor=actor,
            action=action,
            from_state=from_state,
            to_state=to_state,
            note=note,
            details=details or {},
        )
        return TaskDocument(
            schema_version=document.schema_version,
            task=task or document.task,
            events=(*document.events, event),
        )

    def _update(
        self,
        document: TaskDocument,
        *,
        state: ProjectTaskState,
        at: datetime,
        paused_from_state: ProjectTaskState | None = None,
        usage: BudgetUsage | None = None,
        channel_verified: bool | None = None,
    ) -> TaskRecord:
        current = document.task
        return TaskRecord(
            **{
                **current.model_dump(),
                "state": state,
                "paused_from_state": paused_from_state,
                "usage": usage if usage is not None else current.usage,
                "channel_verified": (
                    channel_verified
                    if channel_verified is not None
                    else current.channel_verified
                ),
                "updated_at": at,
            }
        )

    def create_task(
        self,
        *,
        task_id: str,
        plan: TaskPlan,
        actor: str,
        now: datetime | None = None,
    ) -> TaskDocument:
        if not actor.strip():
            raise ValueError("actor 不能为空")
        if self.store.exists(task_id):
            raise ValueError(f"任务已存在：{task_id}")
        at = _utc(now)
        frozen = FrozenTaskPlan.freeze(plan, frozen_at=at)
        task = TaskRecord(
            task_id=task_id,
            plan=frozen,
            state=ProjectTaskState.DRAFT,
            usage=BudgetUsage(),
            channel_verified=False,
            created_at=at,
            updated_at=at,
        )
        document = TaskDocument(events=(), task=task)
        document = self._append(
            document,
            actor=actor,
            action="task_created",
            from_state=None,
            to_state=ProjectTaskState.DRAFT,
            at=at,
            note="由企业和产品入口创建；目标网页不是必填",
            details={"plan_id": plan.plan_id, "channel": plan.channel.channel_id},
        )
        document = self._append(
            document,
            actor=actor,
            action="plan_frozen",
            from_state=ProjectTaskState.DRAFT,
            to_state=ProjectTaskState.DRAFT,
            at=at,
            note="冻结问题计划、渠道引用、指标和预算",
            details={"plan_sha256": frozen.plan_sha256},
        )
        self.store.save(document)
        return document

    def load(self, task_id: str) -> TaskDocument:
        return self.store.load(task_id)

    def _save_transition(
        self,
        document: TaskDocument,
        *,
        target: ProjectTaskState,
        actor: str,
        at: datetime,
        action: str,
        note: str = "",
        details: dict[str, str] | None = None,
        paused_from_state: ProjectTaskState | None = None,
        usage: BudgetUsage | None = None,
        channel_verified: bool | None = None,
    ) -> TaskDocument:
        task = self._update(
            document,
            state=target,
            at=at,
            paused_from_state=paused_from_state,
            usage=usage,
            channel_verified=channel_verified,
        )
        updated = self._append(
            document,
            actor=actor,
            action=action,
            from_state=document.task.state,
            to_state=target,
            at=at,
            note=note,
            details=details,
            task=task,
        )
        self.store.save(updated)
        return updated

    def approve(
        self,
        task_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        if document.task.state != ProjectTaskState.DRAFT:
            raise TaskTransitionError("只有 draft 任务可以批准")
        if not actor.strip():
            raise ValueError("actor 不能为空")
        return self._save_transition(
            document,
            target=ProjectTaskState.APPROVED,
            actor=actor,
            at=_utc(now),
            action="approved",
            note=note or "冻结计划获批",
        )

    def transition(
        self,
        task_id: str,
        target: ProjectTaskState,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        current = document.task.state
        if target not in CORE_TRANSITIONS.get(current, frozenset()):
            raise TaskTransitionError(
                f"不允许状态转换：{current.value} -> {target.value}"
            )
        if not actor.strip():
            raise ValueError("actor 不能为空")
        if target == ProjectTaskState.MEASURING and not document.task.channel_verified:
            raise TaskTransitionError(
                "渠道能力尚未验证，不能进入 measuring；先执行 T16 渠道预检"
            )
        if current == ProjectTaskState.PAUSED:
            raise TaskTransitionError("暂停状态必须先恢复")
        return self._save_transition(
            document,
            target=target,
            actor=actor,
            at=_utc(now),
            action="transition",
            note=note,
            details={"from_state": current.value, "to_state": target.value},
        )

    def pause(
        self,
        task_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        current = document.task.state
        if current not in PAUSABLE_STATES:
            raise TaskTransitionError(
                f"当前状态 {current.value} 不能暂停"
            )
        if not actor.strip():
            raise ValueError("actor 不能为空")
        return self._save_transition(
            document,
            target=ProjectTaskState.PAUSED,
            actor=actor,
            at=_utc(now),
            action="paused",
            paused_from_state=current,
            note=note,
        )

    def resume(
        self,
        task_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        if document.task.state != ProjectTaskState.PAUSED:
            raise TaskTransitionError("只有 paused 任务可以恢复")
        previous = document.task.paused_from_state
        if previous is None:
            raise TaskTransitionError("暂停任务缺少暂停前状态")
        if not actor.strip():
            raise ValueError("actor 不能为空")
        return self._save_transition(
            document,
            target=previous,
            actor=actor,
            at=_utc(now),
            action="resumed",
            note=note,
            paused_from_state=None,
        )

    def cancel(
        self,
        task_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        current = document.task.state
        if current in {ProjectTaskState.CANCELLED, ProjectTaskState.REPORTED}:
            raise TaskTransitionError(f"当前状态 {current.value} 不能取消")
        if not actor.strip():
            raise ValueError("actor 不能为空")
        return self._save_transition(
            document,
            target=ProjectTaskState.CANCELLED,
            actor=actor,
            at=_utc(now),
            action="cancelled",
            note=note,
            paused_from_state=None,
        )

    def amend_budget(
        self,
        task_id: str,
        *,
        budget: MeasurementBudget,
        actor: str,
        reason: str,
        now: datetime | None = None,
        expected_plan_sha256: str | None = None,
    ) -> TaskDocument:
        """在进入 measuring 前按审计记录修订资源限额，保留旧哈希。"""
        document = self.load(task_id)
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
        new_frozen = FrozenTaskPlan.freeze(new_plan, frozen_at=_utc(now))
        task = TaskRecord(
            **{
                **document.task.model_dump(),
                "plan": new_frozen,
                "updated_at": _utc(now),
            }
        )
        updated = self._append(
            document,
            actor=actor,
            action="budget_amended",
            from_state=document.task.state,
            to_state=document.task.state,
            at=_utc(now),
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
        self.store.save(updated)
        return updated

    def record_usage(
        self,
        task_id: str,
        delta: BudgetUsage,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        document = self.load(task_id)
        current = document.task.state
        if current in TERMINAL_STATES or current == ProjectTaskState.PAUSED:
            raise TaskTransitionError(
                f"当前状态 {current.value} 不接受新增用量"
            )
        if not actor.strip():
            raise ValueError("actor 不能为空")
        usage = document.task.usage.add(delta)
        at = _utc(now)
        details = {
            "model_calls": str(usage.model_calls),
            "prompt_tokens": str(usage.prompt_tokens),
            "completion_tokens": str(usage.completion_tokens),
            "web_searches": str(usage.web_searches),
            "cost_cny": str(usage.cost_cny),
        }
        if usage.exceeds(document.task.plan.plan.budget):
            return self._save_transition(
                document,
                target=ProjectTaskState.BUDGET_EXHAUSTED,
                actor=actor,
                at=at,
                action="budget_exhausted",
                note=note or "用量超过冻结预算，停止派发",
                details=details,
                usage=usage,
            )
        return self._save_transition(
            document,
            target=current,
            actor=actor,
            at=at,
            action="usage_recorded",
            note=note,
            details=details,
            usage=usage,
        )

    def mark_channel_verified(
        self,
        task_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        probe_ref: str,
        note: str = "",
    ) -> TaskDocument:
        """T16 预检完成后登记渠道验证状态；不修改冻结计划。"""
        document = self.load(task_id)
        if not probe_ref.strip():
            raise ValueError("probe_ref 不能为空")
        if not actor.strip():
            raise ValueError("actor 不能为空")
        if document.task.channel_verified:
            raise TaskTransitionError("渠道已经验证")
        at = _utc(now)
        task = self._update(
            document,
            state=document.task.state,
            at=at,
            channel_verified=True,
        )
        updated = self._append(
            document,
            actor=actor,
            action="channel_verified",
            from_state=document.task.state,
            to_state=document.task.state,
            at=at,
            note=note,
            details={"probe_ref": probe_ref},
            task=task,
        )
        self.store.save(updated)
        return updated

    def development_view(self, task_id: str) -> DevelopmentTaskView:
        document = self.load(task_id)
        plan = document.task.plan.plan
        return DevelopmentTaskView(
            task_id=document.task.task_id,
            state=document.task.state,
            project=plan.project,
            queries=plan.queries.development_queries(),
            channel=plan.channel,
            metrics=plan.metrics,
            budget=plan.budget,
            usage=document.task.usage,
            channel_verified=document.task.channel_verified,
        )

    def development_query_ids(self, task_id: str) -> tuple[str, ...]:
        return tuple(
            query.query_id
            for query in self.development_view(task_id).queries
        )

    def hidden_validation_query_ids(self, task_id: str) -> tuple[str, ...]:
        plan: VisibilityQueryPlan = self.load(task_id).task.plan.plan.queries
        return tuple(
            query.query_id
            for query in plan.hidden_validation_queries()
        )
