"""补丁、生成器接口、候选快照与未发送工件。"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Literal, Protocol, Self, Sequence

from pydantic import Field, model_validator

from agentgeo.core import ContractModel, Fact
from agentgeo.core.protocols import EntityEditTool
from agentgeo.knowledge import EntityOptimizationTask, InformationAsset, KnowledgeSnapshot
from agentgeo.optimization.candidate_access import model_inputs, require_candidate_access
from agentgeo.optimization.planning.contracts import (
    ActionBudgetCap,
    EntityPlanStatus,
    PlanAction,
    PlanActionType,
    TruncatedFact,
)


class ExecutionBatchStatus(str, Enum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    NO_ACTION = "no_action"
    SKIPPED = "skipped"
    FAILED = "failed"


class ActionExecutionStatus(str, Enum):
    CANDIDATE_CREATED = "candidate_created"
    ARTIFACT_CREATED = "artifact_created"
    OBSERVED = "observed"
    SKIPPED = "skipped"
    FAILED = "failed"


class ArtifactStatus(str, Enum):
    DRAFT_NOT_SENT = "draft_not_sent"


class ResourceUsage(ContractModel):
    rounds_used: int = Field(default=0, ge=0)
    tool_calls_used: int = Field(default=0, ge=0)
    model_calls_used: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)
    cost_used_cny: Decimal = Field(
        default=Decimal("0"), ge=0, allow_inf_nan=False
    )


class PatchGenerationError(RuntimeError):
    def __init__(self, message: str, *, usage: ResourceUsage | None = None):
        super().__init__(message)
        self.usage = usage or ResourceUsage()


class PatchProposal(ContractModel):
    content: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    generator_version: str = Field(min_length=1)
    usage: ResourceUsage = Field(default_factory=ResourceUsage)

    @model_validator(mode="after")
    def _validate_proposal(self) -> Self:
        if len(set(self.fact_ids)) != len(self.fact_ids):
            raise ValueError("补丁事实 ID 不能重复")
        return self


class AppliedPatch(ContractModel):
    patch_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    change_kind: Literal["edited", "created"]
    asset_id: str = Field(min_length=1)
    base_version_id: str | None = None
    new_version_id: str = Field(min_length=1)
    new_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fact_ids: tuple[str, ...] = ()
    summary: str = Field(min_length=1)
    generator_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_patch(self) -> Self:
        if self.change_kind == "edited" and self.base_version_id is None:
            raise ValueError("编辑补丁必须保留基础版本")
        if self.change_kind == "created" and self.base_version_id is not None:
            raise ValueError("新建补丁不能声明基础版本")
        if len(set(self.fact_ids)) != len(self.fact_ids):
            raise ValueError("补丁事实 ID 不能重复")
        return self


class EvidenceRequest(ContractModel):
    request_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    gap_ids: tuple[str, ...] = ()
    fact_ids: tuple[str, ...] = Field(min_length=1)
    target_asset_id: str | None = None
    title: str = Field(min_length=1)
    request_text: str = Field(min_length=1)
    required_materials: tuple[str, ...] = Field(min_length=1)
    status: ArtifactStatus = ArtifactStatus.DRAFT_NOT_SENT


class CorrectionTicket(ContractModel):
    ticket_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    target_asset_id: str = Field(min_length=1)
    source_url: str | None = None
    gap_ids: tuple[str, ...] = ()
    fact_ids: tuple[str, ...] = Field(min_length=1)
    title: str = Field(min_length=1)
    issue_summary: str = Field(min_length=1)
    requested_change: str = Field(min_length=1)
    fact_statements: tuple[str, ...] = Field(min_length=1)
    status: ArtifactStatus = ArtifactStatus.DRAFT_NOT_SENT


class ActionExecution(ContractModel):
    action_id: str = Field(min_length=1)
    action_type: PlanActionType
    edit_tool: EntityEditTool | None = Field(default=None, exclude_if=lambda v: v is None)
    excerpts: tuple[TruncatedFact, ...] = Field(default=(), exclude_if=lambda v: not v)
    status: ActionExecutionStatus
    gap_ids: tuple[str, ...] = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    target_asset_id: str | None = None
    target_location: str | None = None
    base_version_id: str | None = None
    new_version_id: str | None = None
    output_asset_id: str | None = None
    artifact_id: str | None = None
    budget_cap: ActionBudgetCap
    resource_usage: ResourceUsage = Field(default_factory=ResourceUsage)
    generator_version: str | None = None
    reason: str | None = None
    error: str | None = None
    summary: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_execution(self) -> Self:
        if self.status == ActionExecutionStatus.CANDIDATE_CREATED:
            if not self.new_version_id or not self.output_asset_id:
                raise ValueError("候选行动必须输出资产和版本 ID")
        if self.status == ActionExecutionStatus.ARTIFACT_CREATED:
            if not self.artifact_id:
                raise ValueError("工件行动必须输出工件 ID")
        if self.status in {
            ActionExecutionStatus.SKIPPED,
            ActionExecutionStatus.FAILED,
        } and not self.reason:
            raise ValueError("跳过或失败行动必须记录原因")
        if self.status == ActionExecutionStatus.FAILED and not self.error:
            raise ValueError("失败行动必须记录错误消息")
        if self.status != ActionExecutionStatus.CANDIDATE_CREATED and (
            self.new_version_id or self.output_asset_id
        ):
            raise ValueError("只有候选行动可以输出新版本或资产")
        if self.status != ActionExecutionStatus.ARTIFACT_CREATED and self.artifact_id:
            raise ValueError("只有工件行动可以输出工件 ID")
        for values in (self.gap_ids, self.fact_ids):
            if len(set(values)) != len(values):
                raise ValueError("行动差距/事实 ID 不能重复")
        return self


class EntityExecutionResult(ContractModel):
    execution_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    plan_status: EntityPlanStatus
    status: ExecutionBatchStatus
    existing_asset_edits_enabled: bool
    actions: tuple[ActionExecution, ...] = ()
    candidate_snapshot: KnowledgeSnapshot | None = None
    verification_ready: bool
    accepted_snapshot_id: str = Field(min_length=1)
    accepted_snapshot_unchanged: bool
    patch_records: tuple[AppliedPatch, ...] = ()
    evidence_requests: tuple[EvidenceRequest, ...] = ()
    correction_tickets: tuple[CorrectionTicket, ...] = ()
    resource_usage: ResourceUsage
    errors: tuple[str, ...] = ()
    stop_reason: str | None = None
    summary: str = Field(min_length=1)

    def require_candidate_access(
        self, task: EntityOptimizationTask, *, publish: bool = False,
    ) -> None:
        require_candidate_access(self, task, publish=publish)

    def model_inputs(
        self, task: EntityOptimizationTask, model_id: str | None,
    ) -> tuple[EntityOptimizationTask, Self]:
        return model_inputs(self, task, model_id)

    def with_model_view(self, snapshot: KnowledgeSnapshot, actions: tuple[ActionExecution, ...]) -> Self:
        """保留获准行动的用量，去掉工单与历史。"""
        return self.model_copy(update={
            "candidate_snapshot": snapshot, "correction_tickets": (), "evidence_requests": (),
            "actions": actions,
            "resource_usage": ResourceUsage(**{
                key: sum(getattr(a.resource_usage, key) for a in actions) for key in ResourceUsage.model_fields
            }),
        })

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if not self.accepted_snapshot_unchanged:
            raise ValueError("T06 不得修改已接受快照")
        if self.plan_status != EntityPlanStatus.PLANNED and self.actions:
            raise ValueError("非 planned 计划不得执行行动")
        action_ids = [action.action_id for action in self.actions]
        if len(set(action_ids)) != len(action_ids):
            raise ValueError("执行行动 ID 不能重复")
        if len({item.patch_id for item in self.patch_records}) != len(
            self.patch_records
        ):
            raise ValueError("补丁 ID 不能重复")
        if len({item.request_id for item in self.evidence_requests}) != len(
            self.evidence_requests
        ):
            raise ValueError("补证请求 ID 不能重复")
        if len({item.ticket_id for item in self.correction_tickets}) != len(
            self.correction_tickets
        ):
            raise ValueError("纠错工单 ID 不能重复")
        candidate_action_ids = {
            action.action_id
            for action in self.actions
            if action.status == ActionExecutionStatus.CANDIDATE_CREATED
        }
        patch_action_ids = {patch.action_id for patch in self.patch_records}
        if candidate_action_ids != patch_action_ids:
            raise ValueError("每个候选行动必须有且仅有一条补丁记录")
        if candidate_action_ids and self.candidate_snapshot is None:
            raise ValueError("产生候选行动时必须保留候选快照")
        if not candidate_action_ids and self.candidate_snapshot is not None:
            raise ValueError("没有候选行动时不得生成候选快照")
        expected_ready = (
            self.status == ExecutionBatchStatus.COMPLETED
            and self.candidate_snapshot is not None
        )
        if self.verification_ready != expected_ready:
            raise ValueError("verification_ready 与执行状态/候选快照不一致")
        successes = {
            ActionExecutionStatus.CANDIDATE_CREATED,
            ActionExecutionStatus.ARTIFACT_CREATED,
            ActionExecutionStatus.OBSERVED,
        }
        statuses = {action.status for action in self.actions}
        if self.status == ExecutionBatchStatus.NO_ACTION:
            if self.actions:
                raise ValueError("no_action 不得包含行动")
        elif self.status == ExecutionBatchStatus.COMPLETED:
            if not self.actions or any(
                action.status not in successes for action in self.actions
            ):
                raise ValueError("completed 要求全部行动成功")
        elif self.status == ExecutionBatchStatus.PARTIAL:
            if not statuses.intersection(successes) or statuses <= successes:
                raise ValueError("partial 必须同时包含成功和未成功行动")
        elif self.status == ExecutionBatchStatus.FAILED:
            if not self.actions or statuses.intersection(successes):
                raise ValueError("failed 要求无成功行动")
            if ActionExecutionStatus.FAILED not in statuses:
                raise ValueError("failed 必须至少有一条失败行动")
        elif self.status == ExecutionBatchStatus.SKIPPED:
            if not self.actions or statuses != {
                ActionExecutionStatus.SKIPPED
            }:
                raise ValueError("skipped 要求全部行动跳过")
        total_rounds = sum(action.resource_usage.rounds_used for action in self.actions)
        total_tools = sum(
            action.resource_usage.tool_calls_used for action in self.actions
        )
        total_calls = sum(
            action.resource_usage.model_calls_used for action in self.actions
        )
        total_tokens = sum(
            action.resource_usage.tokens_used for action in self.actions
        )
        total_cost = sum(
            (action.resource_usage.cost_used_cny for action in self.actions),
            Decimal("0"),
        )
        if (
            total_rounds != self.resource_usage.rounds_used
            or total_tools != self.resource_usage.tool_calls_used
            or total_calls != self.resource_usage.model_calls_used
            or total_tokens != self.resource_usage.tokens_used
            or total_cost != self.resource_usage.cost_used_cny
        ):
            raise ValueError("总资源用量必须等于行动用量之和")
        if (
            self.candidate_snapshot is not None
            and self.candidate_snapshot.snapshot_id == self.accepted_snapshot_id
        ):
            raise ValueError("候选快照必须拥有独立 ID")
        return self


class PatchGenerator(Protocol):
    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal: ...
