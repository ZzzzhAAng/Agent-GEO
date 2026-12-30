"""正式 GEO 业务的核心不可变契约。

这些模型不包含实验规则、隐藏题、标准答案或模型服务凭据。任务只接受
已审核且公开的事实；模型配置使用引用标识而不是密钥正文。
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .protocols import (
    ALLOWED_TOOLS, LEGACY_PAGE_PROTOCOL, LEGACY_PAGE_TOOLS, PROTOCOL_VERSION, active_page_tools,
)


class ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class VerificationDecision(ContractModel):
    status: Literal["pass", "reject", "review"]
    reasons: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_reasons(self) -> Self:
        if any(not reason.strip() for reason in self.reasons):
            raise ValueError("核验原因不能为空")
        return self


class FactReviewStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class FactVisibility(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"


class SampleStatus(str, Enum):
    OK = "ok"
    INVALID_RESPONSE = "invalid_response"
    ERROR = "error"


class MeasurementPhase(str, Enum):
    BASELINE = "baseline"
    OPTIMIZED = "optimized"


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require_timezone_aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return value


class ContentVersion(ContractModel):
    version_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    version_number: int = Field(ge=0)
    parent_version_id: str | None = Field(default=None, min_length=1)
    html: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _created_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_version(self) -> Self:
        if self.content_sha256 != sha256_text(self.html):
            raise ValueError("content_sha256 与 HTML 内容不一致")
        if self.parent_version_id == self.version_id:
            raise ValueError("版本不能以自身为父版本")
        return self

    @classmethod
    def create(
        cls,
        *,
        version_id: str,
        entity_id: str,
        version_number: int,
        html: str,
        created_at: datetime,
        parent_version_id: str | None = None,
    ) -> Self:
        return cls(
            version_id=version_id,
            entity_id=entity_id,
            version_number=version_number,
            parent_version_id=parent_version_id,
            html=html,
            content_sha256=sha256_text(html.strip()),
            created_at=created_at,
        )


class CompetitorSnapshot(ContractModel):
    document_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    html: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime

    @field_validator("captured_at")
    @classmethod
    def _captured_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_hash(self) -> Self:
        if self.content_sha256 != sha256_text(self.html):
            raise ValueError("content_sha256 与竞品 HTML 内容不一致")
        return self

    @classmethod
    def create(
        cls,
        *,
        document_id: str,
        title: str,
        html: str,
        captured_at: datetime,
    ) -> Self:
        return cls(
            document_id=document_id,
            title=title,
            html=html,
            content_sha256=sha256_text(html.strip()),
            captured_at=captured_at,
        )


class QueryItem(ContractModel):
    query_id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class Fact(ContractModel):
    fact_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    applies_to_version: str | None = Field(default=None, min_length=1)
    attribute: str = Field(min_length=1)
    value: str = Field(min_length=1)
    unit: str | None = Field(default=None, min_length=1)
    conditions: tuple[str, ...] = ()
    source_ref: str = Field(min_length=1)
    effective_from: date | None = None
    effective_to: date | None = None
    review_status: FactReviewStatus
    visibility: FactVisibility
    reviewed_by: str | None = Field(default=None, min_length=1)
    reviewed_at: datetime | None = None

    @property
    def display_value(self) -> str:
        if self.unit and not self.value.endswith(self.unit):
            return self.value + self.unit
        return self.value

    def question(self, subject: str) -> str:
        """公开 FAQ 的问题取自批准字段，不复制开发题或用户原答。"""
        scope = "、".join(filter(None, (self.applies_to_version, *self.conditions)))
        prefix = f"在{scope}条件下，" if scope else ""
        return f"{prefix}{subject}的{self.attribute}是什么？"

    def statement(self) -> str:
        scope = []
        if self.applies_to_version:
            scope.append(f"适用版本：{self.applies_to_version}")
        scope.extend(f"条件：{condition}" for condition in self.conditions)
        qualifiers = "（" + "；".join(scope) + "）" if scope else ""
        return f"{self.attribute}：{self.display_value}{qualifiers}"

    @field_validator("conditions")
    @classmethod
    def _valid_conditions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not condition.strip() for condition in value):
            raise ValueError("事实条件不能包含空字符串")
        if len(set(value)) != len(value):
            raise ValueError("事实条件不能重复")
        return value

    @field_validator("reviewed_at")
    @classmethod
    def _reviewed_at_has_timezone(cls, value: datetime | None) -> datetime | None:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_review_and_dates(self) -> Self:
        if (
            self.effective_from is not None
            and self.effective_to is not None
            and self.effective_to < self.effective_from
        ):
            raise ValueError("effective_to 不能早于 effective_from")
        if self.review_status == FactReviewStatus.APPROVED:
            if self.reviewed_by is None or self.reviewed_at is None:
                raise ValueError("已批准事实必须包含审核人和审核时间")
        return self


class SourceAssignment(ContractModel):
    label: str = Field(min_length=1)
    document_id: str = Field(min_length=1)


class TokenUsage(ContractModel):
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_total(self) -> Self:
        if (
            self.total_tokens is not None
            and self.prompt_tokens is not None
            and self.completion_tokens is not None
            and self.total_tokens != self.prompt_tokens + self.completion_tokens
        ):
            raise ValueError("total_tokens 必须等于 prompt_tokens 与 completion_tokens 之和")
        return self


class ModelConfigRefs(ContractModel):
    master: str | None = Field(default=None, min_length=1, max_length=128)
    assessment: str = Field(min_length=1, max_length=128)
    diagnosis: str = Field(min_length=1, max_length=128)
    optimization: str = Field(min_length=1, max_length=128)
    verification: str = Field(min_length=1, max_length=128)

    @field_validator("master", "assessment", "diagnosis", "optimization", "verification")
    @classmethod
    def _configuration_reference_only(cls, value: str | None) -> str | None:
        if value is None:
            return value
        lowered = value.lower()
        if any(marker in lowered for marker in ("sk-", "bearer ", "http://", "https://")):
            raise ValueError("模型配置字段只能使用配置引用，不能是接口地址或密钥")
        return value


class BudgetLimits(ContractModel):
    max_rounds: int = Field(ge=1, le=3)
    max_tool_calls: int = Field(ge=1, le=6)
    max_model_calls: int = Field(ge=1)
    max_tokens: int = Field(ge=1)
    max_cost_cny: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)


class MeasurementSample(ContractModel):
    run_id: str = Field(min_length=1)
    group_id: str = Field(min_length=1)
    phase: MeasurementPhase
    pair_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    attempt: int = Field(default=1, ge=1)
    query_id: str = Field(min_length=1)
    query_version: str = Field(min_length=1)
    source_order: tuple[str, ...] = Field(min_length=1)
    source_map: tuple[SourceAssignment, ...] = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    answer: str = ""
    cited_labels: tuple[str, ...] = ()
    status: SampleStatus
    error: str = ""
    usage: TokenUsage | None = None

    @model_validator(mode="after")
    def _validate_sample(self) -> Self:
        if len(set(self.source_order)) != len(self.source_order):
            raise ValueError("source_order 中的资料标签不能重复")
        assignment_labels = [assignment.label for assignment in self.source_map]
        if len(set(assignment_labels)) != len(assignment_labels):
            raise ValueError("source_map 中的资料标签不能重复")
        if set(assignment_labels) != set(self.source_order):
            raise ValueError("source_order 与 source_map 必须覆盖同一组资料标签")
        if not set(self.cited_labels).issubset(assignment_labels):
            raise ValueError("cited_labels 必须来自 source_map")
        if len(set(self.cited_labels)) != len(self.cited_labels):
            raise ValueError("cited_labels 不能重复")
        if self.status == SampleStatus.OK:
            if not self.answer.strip():
                raise ValueError("有效样本必须包含答案")
            if self.error:
                raise ValueError("有效样本不能包含错误字段")
        else:
            if not self.error.strip():
                raise ValueError("错误或无效样本必须记录错误原因")
            if self.cited_labels:
                raise ValueError("错误或无效样本不能计为引用")
        return self


class OptimizationTask(ContractModel):
    task_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    original_version: ContentVersion
    competitors: tuple[CompetitorSnapshot, ...] = Field(min_length=1)
    queries: tuple[QueryItem, ...] = Field(min_length=1)
    query_set_version: str = Field(min_length=1)
    approved_facts: tuple[Fact, ...]
    model_refs: ModelConfigRefs
    allowed_tools: frozenset[str] = Field(min_length=1)
    budget: BudgetLimits
    protocol_version: str = PROTOCOL_VERSION

    def for_execution(self) -> Self:
        """在旧任务的副本上收窄授权，存档版本及权限原样保留。"""
        allowed = active_page_tools(self.allowed_tools)
        if self.protocol_version == PROTOCOL_VERSION and allowed == self.allowed_tools:
            return self
        return self.model_copy(update={"protocol_version": PROTOCOL_VERSION, "allowed_tools": allowed})

    @model_validator(mode="after")
    def _validate_task(self) -> Self:
        if self.protocol_version not in {PROTOCOL_VERSION, LEGACY_PAGE_PROTOCOL}:
            raise ValueError(f"未知单页 protocol_version，当前版本为 {PROTOCOL_VERSION}")
        if self.original_version.entity_id != self.entity_id:
            raise ValueError("原始内容版本的 entity_id 与任务不一致")
        fact_ids = [fact.fact_id for fact in self.approved_facts]
        if len(set(fact_ids)) != len(fact_ids):
            raise ValueError("approved_facts 不能包含重复 fact_id")
        for fact in self.approved_facts:
            if fact.entity_id != self.entity_id:
                raise ValueError("approved_facts 的 entity_id 与任务不一致")
            if fact.review_status != FactReviewStatus.APPROVED:
                raise ValueError("任务只能携带已批准事实")
            if fact.visibility != FactVisibility.PUBLIC:
                raise ValueError("任务只能携带允许公开的事实")
        competitor_ids = [item.document_id for item in self.competitors]
        if len(set(competitor_ids)) != len(competitor_ids):
            raise ValueError("competitors 不能包含重复 document_id")
        query_ids = [query.query_id for query in self.queries]
        if len(set(query_ids)) != len(query_ids):
            raise ValueError("queries 不能包含重复 query_id")
        tools = LEGACY_PAGE_TOOLS if self.protocol_version == LEGACY_PAGE_PROTOCOL else ALLOWED_TOOLS
        unknown_tools = self.allowed_tools - tools
        if unknown_tools:
            raise ValueError("工具不在单页白名单中：" + ", ".join(sorted(unknown_tools)))
        return self
