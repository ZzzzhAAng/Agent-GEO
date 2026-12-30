"""M4 项目任务服务。

所有状态变化写审计，预算修订保留原计划摘要。开发侧视图只返回开发题，
隐藏验证题留在计划中，不进入优化上下文。
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import wraps

from agentgeo.core import BudgetLimits, sha256_text

from . import accounting
from .audit import append_event, apply_transition
from .checkpoint import apply_checkpoint
from .contracts import (
    BudgetUsage,
    DevelopmentTaskView,
    FrozenTaskPlan,
    MeasurementBudget,
    ProjectTaskState,
    TaskDocument,
    TaskPlan,
    TaskRecord,
    VisibilityQueryPlan,
)
from .state_machine import (
    CORE_TRANSITIONS,
    PAUSABLE_STATES,
    TaskBudgetExceeded as TaskBudgetExceeded,
    TaskTransitionError,
)
from .store import ProjectTaskStore


def _utc(value: datetime | None) -> datetime:
    now = value or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return now


def _atomic(method):
    """同一任务的读取、校验、更新和一次性保存均在锁内完成。"""
    @wraps(method)
    def mutate(self, *args, **kwargs):
        task_id = args[0] if args else kwargs["task_id"]
        with self.store.transaction(task_id):
            updated = method(self, *args, **kwargs)
            self.store.save(updated)
            return updated
    return mutate


class ProjectTaskService:
    def __init__(self, store: ProjectTaskStore):
        self.store = store

    @_atomic
    def create_task(
        self,
        *,
        task_id: str,
        plan: TaskPlan,
        actor: str,
        entity_scope: str | None = None,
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
        if plan.entity_scope_sha256 != (sha256_text(entity_scope) if entity_scope else None):
            raise TaskTransitionError("实体范围与计划绑定不一致")
        document = TaskDocument(
            events=(), task=task, artifacts={"scope": entity_scope} if entity_scope else {},
        )
        document = append_event(
            document,
            actor=actor,
            action="task_created",
            from_state=None,
            to_state=ProjectTaskState.DRAFT,
            at=at,
            note="由企业和产品入口创建；目标网页不是必填",
            details={"plan_id": plan.plan_id, "channel": plan.channel.channel_id},
        )
        return append_event(
            document,
            actor=actor,
            action="plan_frozen",
            from_state=ProjectTaskState.DRAFT,
            to_state=ProjectTaskState.DRAFT,
            at=at,
            note="冻结问题计划、渠道引用、指标和预算",
            details={"plan_sha256": frozen.plan_sha256},
        )

    def load(self, task_id: str) -> TaskDocument:
        return self.store.load(task_id)

    @_atomic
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
        return apply_transition(
            document,
            target=ProjectTaskState.APPROVED,
            actor=actor,
            at=_utc(now),
            action="approved",
            note=note or "冻结计划获批",
        )

    @_atomic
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
        if document.task.plan.plan.entity_scope_sha256 or target in {
            ProjectTaskState.APPROVED, ProjectTaskState.LIVE_VERIFIED,
            ProjectTaskState.WAITING_RETEST, ProjectTaskState.REMEASURING,
            ProjectTaskState.DIAGNOSING,
        }:
            raise TaskTransitionError("该转换需要专用审批或有凭据的企业流程")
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
        return apply_transition(
            document,
            target=target,
            actor=actor,
            at=_utc(now),
            action="transition",
            note=note,
            details={"from_state": current.value, "to_state": target.value},
        )

    @_atomic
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
        return apply_transition(
            document,
            target=ProjectTaskState.PAUSED,
            actor=actor,
            at=_utc(now),
            action="paused",
            paused_from_state=current,
            note=note,
        )

    @_atomic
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
        return apply_transition(
            document,
            target=previous,
            actor=actor,
            at=_utc(now),
            action="resumed",
            note=note,
            paused_from_state=None,
        )

    @_atomic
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
        return apply_transition(
            document,
            target=ProjectTaskState.CANCELLED,
            actor=actor,
            at=_utc(now),
            action="cancelled",
            note=note,
            paused_from_state=None,
        )

    @_atomic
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
        return accounting.amend_budget(
            self.load(task_id), budget=budget, actor=actor, reason=reason,
            at=_utc(now), expected_plan_sha256=expected_plan_sha256,
        )

    @_atomic
    def record_usage(
        self,
        task_id: str,
        delta: BudgetUsage,
        *,
        actor: str,
        now: datetime | None = None,
        note: str = "",
    ) -> TaskDocument:
        return accounting.record_usage(
            self.load(task_id), delta, actor=actor, at=_utc(now), note=note,
        )

    @_atomic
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
        if document.task.state == ProjectTaskState.PAUSED:
            raise TaskTransitionError("暂停状态必须先恢复")
        return apply_transition(
            document, target=document.task.state, actor=actor, at=_utc(now),
            action="channel_verified", note=note, details={"probe_ref": probe_ref},
            channel_verified=True,
        )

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

    @_atomic
    def commit_checkpoint(
        self, task_id: str, *, sequence: int, target: ProjectTaskState, action: str,
        entity_limits: BudgetLimits, actor: str = "enterprise-master",
        artifacts: dict[str, str] | None = None, details: dict[str, str] | None = None,
        usage: BudgetUsage | None = None,
    ) -> TaskDocument:
        """企业编排提交已授权的阶段结果，按原始派发序号核对并结算。"""
        return apply_checkpoint(
            self.load(task_id), sequence=sequence, target=target, action=action,
            entity_limits=entity_limits, actor=actor, at=_utc(None),
            artifacts=artifacts, details=details, usage=usage,
        )
