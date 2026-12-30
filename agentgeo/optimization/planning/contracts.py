"""T05 实体优化计划契约。"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Self

from pydantic import Field, model_validator

from agentgeo.core import BudgetLimits, ContractModel
from agentgeo.core.protocols import EntityEditTool


class EntityPlanStatus(str, Enum):
    PLANNED = "planned"
    NO_CHANGE = "no_change"
    NEEDS_REVIEW = "needs_review"
    BLOCKED = "blocked"
    MEASUREMENT_FAILED = "measurement_failed"


class PlanActionType(str, Enum):
    COLLECT_EVIDENCE = "collect_evidence"
    EDIT_EXISTING_ASSET = "edit_existing_asset"
    CREATE_ASSET = "create_asset"
    EXTERNAL_CORRECTION = "external_correction"
    OBSERVE = "observe"


class PlanRisk(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class DeferralReason(str, Enum):
    REQUIRES_REVIEW = "requires_review"
    NON_ACTIONABLE = "non_actionable"
    NO_EDIT_PERMISSION = "no_edit_permission"
    ACTION_NOT_ALLOWED = "action_not_allowed"
    INSUFFICIENT_BUDGET = "insufficient_budget"
    COST_UNAVAILABLE = "cost_unavailable"


class ActionBudgetCap(ContractModel):
    max_rounds: int = Field(ge=0)
    max_tool_calls: int = Field(ge=0)
    max_model_calls: int = Field(ge=0)
    max_tokens: int = Field(ge=0)
    max_cost_cny: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )


class DeferredGap(ContractModel):
    gap_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    reason: DeferralReason
    note: str = Field(min_length=1)


class PlanMeasurementFailure(ContractModel):
    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    error: str = Field(min_length=1)


class TruncatedFact(ContractModel):
    """在冻结的可见正文中定位批准值，所有偏移均以字符计。"""
    fact_id: str
    query_id: str
    chunk_id: str
    asset_version_id: str
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    visible_end: int = Field(ge=0)
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class PlanAction(ContractModel):
    action_id: str = Field(min_length=1)
    action_type: PlanActionType
    edit_tool: EntityEditTool | None = Field(default=None, exclude_if=lambda v: v is None)
    excerpts: tuple[TruncatedFact, ...] = Field(default=(), exclude_if=lambda v: not v)
    title: str = Field(min_length=1)
    gap_ids: tuple[str, ...] = Field(min_length=1)
    query_ids: tuple[str, ...] = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    target_asset_id: str | None = None
    target_location: str | None = None
    depends_on_action_ids: tuple[str, ...] = ()
    expected_metrics: tuple[str, ...] = Field(min_length=1)
    risk_level: PlanRisk
    risk_notes: str = Field(min_length=1)
    budget_cap: ActionBudgetCap
    stop_conditions: tuple[str, ...] = Field(min_length=1)
    preconditions: tuple[str, ...] = ()
    rationale: str = Field(min_length=1)
    critical: bool
    business_priority: float = Field(ge=0, allow_inf_nan=False)
    evidence_strength: float = Field(ge=0, le=1)
    affected_query_count: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_action(self) -> Self:
        for field_name in (
            "gap_ids",
            "query_ids",
            "fact_ids",
            "depends_on_action_ids",
            "expected_metrics",
            "stop_conditions",
            "preconditions",
        ):
            values = getattr(self, field_name)
            if len(set(values)) != len(values):
                raise ValueError(f"{field_name} 不能重复")
        if self.edit_tool is not None and self.action_type != PlanActionType.EDIT_EXISTING_ASSET:
            raise ValueError("只有编辑已有资产的行动可以绑定编辑器")
        if self.excerpts and (
            self.edit_tool != "bluf_optimization" or len(self.excerpts) != len(self.fact_ids)
            or {e.fact_id for e in self.excerpts} != set(self.fact_ids)
            or any(e.query_id not in self.query_ids or e.start >= e.end or e.end <= e.visible_end
                   for e in self.excerpts)
        ):
            raise ValueError("截断区间须对应同一行动的问题、事实和可见边界")
        if self.action_id in self.depends_on_action_ids:
            raise ValueError("行动不能依赖自身")
        if self.affected_query_count != len(self.query_ids):
            raise ValueError("affected_query_count 必须等于 query_ids 数量")
        if self.action_type in {
            PlanActionType.EDIT_EXISTING_ASSET,
            PlanActionType.EXTERNAL_CORRECTION,
        }:
            if self.target_asset_id is None:
                raise ValueError("资产修改/纠错行动必须指定目标资产")
        if self.action_type == PlanActionType.CREATE_ASSET:
            if self.target_asset_id is not None or not self.target_location:
                raise ValueError("新建资产行动必须指定新建位置且不能指定已有资产")
        return self


class EntityOptimizationPlan(ContractModel):
    plan_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    status: EntityPlanStatus
    existing_asset_edits_enabled: bool
    actions: tuple[PlanAction, ...] = ()
    deferred_gaps: tuple[DeferredGap, ...] = ()
    measurement_failures: tuple[PlanMeasurementFailure, ...] = ()
    budget_limits: BudgetLimits
    budget_committed: ActionBudgetCap
    stop_conditions: tuple[str, ...] = Field(min_length=1)
    summary: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_plan(self) -> Self:
        action_ids = [action.action_id for action in self.actions]
        if len(set(action_ids)) != len(action_ids):
            raise ValueError("行动 ID 不能重复")
        known_action_ids = set(action_ids)
        action_positions = {
            action_id: index for index, action_id in enumerate(action_ids)
        }
        for index, action in enumerate(self.actions):
            if not set(action.depends_on_action_ids) <= known_action_ids:
                raise ValueError("行动依赖引用了不存在的行动")
            if any(
                action_positions[dependency] >= index
                for dependency in action.depends_on_action_ids
            ):
                raise ValueError("行动依赖必须指向更早的行动")
        gap_ids = [
            gap_id
            for action in self.actions
            for gap_id in action.gap_ids
        ] + [gap.gap_id for gap in self.deferred_gaps]
        if len(set(gap_ids)) != len(gap_ids):
            raise ValueError("每个差距最多进入一项行动或一次延期")
        if self.status == EntityPlanStatus.PLANNED:
            if not self.actions:
                raise ValueError("planned 计划必须包含行动")
        elif self.actions:
            raise ValueError("非 planned 计划不能包含行动")
        if self.status == EntityPlanStatus.NO_CHANGE:
            if self.deferred_gaps or self.measurement_failures:
                raise ValueError("无变化计划不能包含延期差距或测量失败")
        if self.status == EntityPlanStatus.NEEDS_REVIEW and not self.deferred_gaps:
            raise ValueError("需复核计划必须列出延期差距")
        if self.status == EntityPlanStatus.BLOCKED and not self.deferred_gaps:
            raise ValueError("受阻计划必须列出延期差距")
        if (
            self.status == EntityPlanStatus.MEASUREMENT_FAILED
            and not self.measurement_failures
        ):
            raise ValueError("测量失败计划必须保留失败记录")
        total_rounds = sum(action.budget_cap.max_rounds for action in self.actions)
        total_tools = sum(
            action.budget_cap.max_tool_calls for action in self.actions
        )
        total_calls = sum(
            action.budget_cap.max_model_calls for action in self.actions
        )
        total_tokens = sum(
            action.budget_cap.max_tokens for action in self.actions
        )
        costs = [
            action.budget_cap.max_cost_cny for action in self.actions
        ]
        total_cost = (
            sum((item for item in costs if item is not None), Decimal("0"))
            if all(item is not None for item in costs)
            else None
        )
        if (
            total_rounds != self.budget_committed.max_rounds
            or total_tools != self.budget_committed.max_tool_calls
            or total_calls != self.budget_committed.max_model_calls
            or total_tokens != self.budget_committed.max_tokens
            or total_cost != self.budget_committed.max_cost_cny
        ):
            raise ValueError("budget_committed 必须等于行动预算之和")
        if total_rounds > self.budget_limits.max_rounds:
            raise ValueError("行动轮次超过任务预算")
        if total_tools > self.budget_limits.max_tool_calls:
            raise ValueError("工具调用超过任务预算")
        if total_calls > self.budget_limits.max_model_calls:
            raise ValueError("模型调用超过任务预算")
        if total_tokens > self.budget_limits.max_tokens:
            raise ValueError("Token 超过任务预算")
        if self.budget_limits.max_cost_cny is not None:
            if total_cost is None or total_cost > self.budget_limits.max_cost_cny:
                raise ValueError("费用超过任务预算或缺少费用估算")
        return self
