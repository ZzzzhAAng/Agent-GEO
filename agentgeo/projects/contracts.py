"""M4 实体可见度任务契约。

项目以企业、品牌和产品为入口，不要求已有目标网页。问题计划同时保存
开发题和隐藏验证题，但开发侧视图只返回开发题；渠道只保存引用标识，
不保存密钥正文。
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel, sha256_text
from agentgeo.core.protocols import EntityEditTool


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return value


class VisibilityIntent(str, Enum):
    DISCOVERY = "discovery"
    FACT = "fact"
    SELECTION = "selection"
    COMPARISON = "comparison"


class QuerySplit(str, Enum):
    DEVELOPMENT = "development"
    HIDDEN_VALIDATION = "hidden_validation"


class ProjectTaskState(str, Enum):
    DRAFT = "draft"
    APPROVED = "approved"
    MEASURING = "measuring"
    ANALYZED = "analyzed"
    DIAGNOSING = "diagnosing"
    PLANNING = "planning"
    GENERATING = "generating"
    VERIFYING = "verifying"
    DECIDING = "deciding"
    OBSERVING = "observing"
    EDITING = "editing"
    REVIEWING = "reviewing"
    AWAITING_PUBLISH = "awaiting_publish"
    LIVE_VERIFIED = "live_verified"
    WAITING_RETEST = "waiting_retest"
    REMEASURING = "remeasuring"
    REPORTED = "reported"
    PAUSED = "paused"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"


class ProjectProfile(ContractModel):
    """企业、品牌和产品的项目入口；目标网页不是必填资产。"""

    project_id: str = Field(min_length=1)
    company_name: str = Field(min_length=1)
    brand: str = Field(min_length=1)
    aliases: tuple[str, ...] = ()
    website_url: str | None = None
    product: str = Field(min_length=1)
    product_entity_id: str | None = Field(default=None, min_length=1)
    target_customers: tuple[str, ...] = ()
    competitors: tuple[str, ...] = ()
    business_objectives: tuple[str, ...] = Field(min_length=1)
    allowed_edit_tools: tuple[EntityEditTool, ...] | None = Field(default=None, exclude_if=lambda v: v is None)
    source_refs: tuple[str, ...] = Field(min_length=1)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _created_at(cls, value: datetime) -> datetime:
        return _aware(value)

    @field_validator("website_url")
    @classmethod
    def _website(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("website_url 必须是 http(s) 地址")
        return value

    @field_validator("source_refs")
    @classmethod
    def _sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("source_refs 不能包含空字符串")
        return value

    @field_validator("aliases", "competitors")
    @classmethod
    def _unique_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = [" ".join(item.split()).casefold() for item in value]
        if len(set(normalized)) != len(normalized):
            raise ValueError("别名或竞品名称不能重复")
        return value

    @model_validator(mode="after")
    def _objectives(self) -> Self:
        if any(not item.strip() for item in self.business_objectives):
            raise ValueError("业务目标不能包含空字符串")
        return self


class QuerySpec(ContractModel):
    relevant_fact_ids: tuple[str, ...] = ()
    query_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    intent: VisibilityIntent
    cluster_id: str = Field(min_length=1)
    split: QuerySplit


class VisibilityQueryPlan(ContractModel):
    plan_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    queries: tuple[QuerySpec, ...] = Field(min_length=1)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _created_at(cls, value: datetime) -> datetime:
        return _aware(value)

    @model_validator(mode="after")
    def _validate_split(self) -> Self:
        query_ids = [query.query_id for query in self.queries]
        if len(set(query_ids)) != len(query_ids):
            raise ValueError("问题 ID 不能重复")
        texts = [" ".join(query.text.split()).casefold() for query in self.queries]
        if len(set(texts)) != len(texts):
            raise ValueError("问题正文不能重复")
        development = {
            query.cluster_id
            for query in self.queries
            if query.split == QuerySplit.DEVELOPMENT
        }
        hidden = {
            query.cluster_id
            for query in self.queries
            if query.split == QuerySplit.HIDDEN_VALIDATION
        }
        if not development or not hidden:
            raise ValueError("必须同时包含开发题和隐藏验证题")
        if development & hidden:
            raise ValueError("开发题与隐藏验证题不能共用语义簇")
        return self

    def development_queries(self) -> tuple[QuerySpec, ...]:
        return tuple(
            query
            for query in self.queries
            if query.split == QuerySplit.DEVELOPMENT
        )

    def hidden_validation_queries(self) -> tuple[QuerySpec, ...]:
        return tuple(
            query
            for query in self.queries
            if query.split == QuerySplit.HIDDEN_VALIDATION
        )


class MetricSpec(ContractModel):
    metric_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    intent_scope: tuple[VisibilityIntent, ...] = Field(min_length=1)
    higher_is_better: bool


class MetricPlan(ContractModel):
    plan_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    primary_metric: MetricSpec
    protection_metrics: tuple[MetricSpec, ...] = ()
    secondary_metrics: tuple[MetricSpec, ...] = ()

    @model_validator(mode="after")
    def _validate_metrics(self) -> Self:
        metrics = (
            self.primary_metric,
            *self.protection_metrics,
            *self.secondary_metrics,
        )
        ids = [metric.metric_id for metric in metrics]
        if len(set(ids)) != len(ids):
            raise ValueError("主指标、保护指标和辅助指标不能重复")
        return self


class MeasurementBudget(ContractModel):
    max_model_calls: int = Field(ge=1)
    max_tokens: int = Field(ge=1)
    max_web_searches: int = Field(ge=0)
    max_cost_cny: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_retries: int = Field(default=2, ge=0, le=5)


class BudgetUsage(ContractModel):
    rounds: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    model_calls: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    unclassified_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    web_searches: int = Field(default=0, ge=0)
    cost_cny: Decimal = Field(default=Decimal("0"), ge=0)
    # 未核实的字段为已知下限，不能把默认零值视为已经结清。
    incomplete_fields: tuple[Literal["tokens", "web_searches", "cost_cny"], ...] = ()

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens + self.unclassified_tokens

    def add(self, delta: "BudgetUsage") -> "BudgetUsage":
        return BudgetUsage(
            rounds=self.rounds + delta.rounds,
            tool_calls=self.tool_calls + delta.tool_calls,
            model_calls=self.model_calls + delta.model_calls,
            prompt_tokens=self.prompt_tokens + delta.prompt_tokens,
            unclassified_tokens=self.unclassified_tokens + delta.unclassified_tokens,
            completion_tokens=self.completion_tokens + delta.completion_tokens,
            web_searches=self.web_searches + delta.web_searches,
            cost_cny=self.cost_cny + delta.cost_cny,
            incomplete_fields=tuple(sorted(set(self.incomplete_fields) | set(delta.incomplete_fields))),
        )

    def exceeds(self, budget: MeasurementBudget) -> bool:
        return (
            self.model_calls > budget.max_model_calls
            or self.total_tokens > budget.max_tokens
            or self.web_searches > budget.max_web_searches
            or (
                budget.max_cost_cny is not None
                and self.cost_cny > budget.max_cost_cny
            )
        )


class ChannelProfile(ContractModel):
    """渠道配置；凭据只保存引用，能力验证由 T16 记录。"""

    channel_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model_id: str | None = None
    credential_ref: str = Field(min_length=1)
    search_mode: Literal["auto", "required", "disabled"] = "required"
    configuration_version: str = Field(min_length=1)
    capabilities_verified: bool = False
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _created_at(cls, value: datetime) -> datetime:
        return _aware(value)

    @field_validator("credential_ref")
    @classmethod
    def _credential_reference(cls, value: str) -> str:
        lowered = value.lower()
        if not value.strip():
            raise ValueError("credential_ref 不能为空")
        if any(
            marker in lowered
            for marker in ("sk-", "bearer ", "http://", "https://")
        ):
            raise ValueError("credential_ref 只能保存引用，不能保存密钥或接口地址")
        return value

    @model_validator(mode="after")
    def _verified_model(self) -> Self:
        if self.capabilities_verified and self.model_id is None:
            raise ValueError("已验证渠道必须包含模型标识")
        return self

    @property
    def requires_probe(self) -> bool:
        return not self.capabilities_verified or self.model_id is None


class TaskPlan(ContractModel):
    entity_scope_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    plan_id: str = Field(min_length=1)
    plan_version: str = Field(min_length=1)
    project: ProjectProfile
    queries: VisibilityQueryPlan
    channel: ChannelProfile
    metrics: MetricPlan
    budget: MeasurementBudget
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _created_at(cls, value: datetime) -> datetime:
        return _aware(value)

    def canonical_payload(self) -> str:
        payload = self.model_dump(mode="json")
        # 兼容尚未绑定产品 ID 的历史计划，不改变旧版本的摘要。
        if self.entity_scope_sha256 is None:
            payload.pop("entity_scope_sha256")
        for question in payload["queries"]["queries"]:
            if not question["relevant_fact_ids"]:
                question.pop("relevant_fact_ids")
        if self.project.product_entity_id is None:
            payload["project"].pop("product_entity_id")
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


class FrozenTaskPlan(ContractModel):
    plan: TaskPlan
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    frozen_at: datetime

    @field_validator("frozen_at")
    @classmethod
    def _frozen_at(cls, value: datetime) -> datetime:
        return _aware(value)

    @classmethod
    def freeze(cls, plan: TaskPlan, *, frozen_at: datetime) -> "FrozenTaskPlan":
        return cls(
            plan=plan,
            plan_sha256=sha256_text(plan.canonical_payload()),
            frozen_at=frozen_at,
        )

    @model_validator(mode="after")
    def _validate_hash(self) -> Self:
        if self.plan_sha256 != sha256_text(self.plan.canonical_payload()):
            raise ValueError("冻结任务计划哈希不一致")
        return self


class TaskRecord(ContractModel):
    task_id: str = Field(min_length=1)
    plan: FrozenTaskPlan
    state: ProjectTaskState = ProjectTaskState.DRAFT
    paused_from_state: ProjectTaskState | None = None
    usage: BudgetUsage = Field(default_factory=BudgetUsage)
    channel_verified: bool = False
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _timestamps(cls, value: datetime) -> datetime:
        return _aware(value)

    @model_validator(mode="after")
    def _pause_consistency(self) -> Self:
        if self.state == ProjectTaskState.PAUSED:
            if self.paused_from_state is None:
                raise ValueError("paused 状态必须记录暂停前状态")
        elif self.paused_from_state is not None:
            raise ValueError("非 paused 状态不能保留暂停前状态")
        return self


class AuditEvent(ContractModel):
    sequence: int = Field(ge=1)
    event_id: str = Field(min_length=1)
    at: datetime = Field()
    actor: str = Field(min_length=1)
    action: str = Field(min_length=1)
    from_state: ProjectTaskState | None = None
    to_state: ProjectTaskState
    note: str = ""
    details: dict[str, str] = Field(default_factory=dict)

    @field_validator("at")
    @classmethod
    def _at(cls, value: datetime) -> datetime:
        return _aware(value)


class TaskDocument(ContractModel):
    schema_version: str = "m4-project-task-v1"
    task: TaskRecord
    events: tuple[AuditEvent, ...] = ()
    artifacts: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _audit_consistency(self) -> Self:
        if self.events:
            sequences = [event.sequence for event in self.events]
            if sequences != list(range(1, len(sequences) + 1)):
                raise ValueError("审计事件序号必须连续")
            if self.events[-1].to_state != self.task.state:
                raise ValueError("最后审计状态与任务当前状态不一致")
        return self


class DevelopmentTaskView(ContractModel):
    """优化侧可见视图；只含开发题，不返回隐藏验证题。"""

    task_id: str
    state: ProjectTaskState
    project: ProjectProfile
    queries: tuple[QuerySpec, ...]
    channel: ChannelProfile
    metrics: MetricPlan
    budget: MeasurementBudget
    usage: BudgetUsage
    channel_verified: bool
