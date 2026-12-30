"""单页评估、编辑结果、版本选择与多轮决策。"""
from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from agentgeo.agents.contracts import DiagnosisDecision, ToolDecision, _AgentModel
from agentgeo.core import ContentVersion, SampleStatus, VerificationDecision
from agentgeo.core.protocols import RetiredPageTool


class AssessmentOutcome(_AgentModel):
    status: SampleStatus
    is_cited: bool = False
    target_mentioned: bool = False
    answer: str = ""
    error: str = ""

    @model_validator(mode="after")
    def _validate_status(self) -> Self:
        if self.status == SampleStatus.OK:
            if not self.answer.strip():
                raise ValueError("有效评估必须包含回答")
            if self.error:
                raise ValueError("有效评估不能包含错误")
        else:
            if not self.error.strip():
                raise ValueError("失败评估必须包含错误原因")
            if self.is_cited:
                raise ValueError("失败评估不能计为引用")
        return self


class _RetiredDecision(_AgentModel):
    """仅解码旧结果，不能用作新的工具决策或执行计划。"""
    tool_name: RetiredPageTool
    target_chunk_index: int = Field(ge=0)
    fact_ids: tuple[()] = ()
    reasoning: str = Field(min_length=1)


class OptimizationResult(_AgentModel):
    task_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    status: Literal[
        "no_change",
        "needs_evidence",
        "verified_edit",
        "verification_rejected",
        "verification_review",
        "measurement_failed",
        "agent_error",
    ]
    stop_reason: str = Field(min_length=1)
    original_version: ContentVersion
    selected_version: ContentVersion
    candidate_version: ContentVersion | None = None
    assessment_before: AssessmentOutcome
    assessment_after: AssessmentOutcome | None = None
    diagnosis: DiagnosisDecision | None = None
    tool_decision: ToolDecision | _RetiredDecision | None = None
    verification: VerificationDecision | None = None
    tool_key_changes: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_selection(self) -> Self:
        if self.status == "verified_edit":
            if (
                self.candidate_version is None
                or self.selected_version != self.candidate_version
            ):
                raise ValueError("verified_edit 必须选择候选版本")
            if self.verification is None or self.verification.status != "pass":
                raise ValueError("verified_edit 必须包含 pass 核验")
        elif self.selected_version != self.original_version:
            raise ValueError("非 verified_edit 结果必须保留原始版本")
        return self


class VersionMetrics(_AgentModel):
    is_cited: bool
    target_mentioned: bool

    @classmethod
    def from_outcome(cls, outcome: AssessmentOutcome) -> Self:
        return cls(
            is_cited=outcome.is_cited if outcome.status == SampleStatus.OK else False,
            target_mentioned=(
                outcome.target_mentioned if outcome.status == SampleStatus.OK else False
            ),
        )


class RoundDecision(_AgentModel):
    round_index: int = Field(ge=1)
    start_version_id: str = Field(min_length=1)
    round_status: str = Field(min_length=1)
    candidate_version_id: str | None = None
    verification_status: str | None = None
    before: VersionMetrics
    after: VersionMetrics | None = None
    decision: Literal["promoted", "rolled_back", "kept_best", "stopped", "error"]
    reason: str = Field(min_length=1)


class IterativeOptimizationResult(_AgentModel):
    task_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    status: Literal[
        "no_change",
        "needs_evidence",
        "verified_edit",
        "no_improvement",
        "measurement_failed",
        "agent_error",
    ]
    stop_reason: str = Field(min_length=1)
    original_version: ContentVersion
    selected_version: ContentVersion
    selected_assessment: AssessmentOutcome
    rounds: tuple[OptimizationResult, ...] = ()
    decisions: tuple[RoundDecision, ...] = ()
    errors: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_final_selection(self) -> Self:
        if self.status == "verified_edit":
            if self.selected_version == self.original_version:
                raise ValueError("verified_edit 必须选择改进版本")
            if not any(
                decision.decision == "promoted"
                and decision.candidate_version_id == self.selected_version.version_id
                for decision in self.decisions
            ):
                raise ValueError("verified_edit 必须来自已晋升的候选版本")
        elif self.selected_version != self.original_version:
            raise ValueError("非 verified_edit 结果必须保留原始版本")
        return self


class PageMetricSnapshot(_AgentModel):
    label: str = Field(min_length=1)
    planned_samples: int = Field(ge=0)
    valid_samples: int = Field(ge=0)
    citation_rate: float | None = Field(default=None, ge=0, le=1)
    mention_rate: float | None = Field(default=None, ge=0, le=1)
    valid_sample_rate: float | None = Field(default=None, ge=0, le=1)
    per_query_citation: dict[str, float | None] = Field(default_factory=dict)
    per_query_mention: dict[str, float | None] = Field(default_factory=dict)
    # 可选的新版配对评估证据：每题按重复序号记录是否可判定及其来源顺序。
    per_query_repeat_citation: dict[str, tuple[float | None, ...]] = Field(
        default_factory=dict
    )
    per_query_repeat_mention: dict[str, tuple[float | None, ...]] = Field(
        default_factory=dict
    )
    per_query_repeat_source_order: dict[
        str, tuple[tuple[str, ...], ...]
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_repeat_metrics(self) -> "PageMetricSnapshot":
        citation_keys = set(self.per_query_repeat_citation)
        mention_keys = set(self.per_query_repeat_mention)
        source_keys = set(self.per_query_repeat_source_order)
        if citation_keys != mention_keys or citation_keys != source_keys:
            raise ValueError("逐重复指标与来源顺序必须覆盖同一组问题")
        for query_id in citation_keys:
            citation = self.per_query_repeat_citation[query_id]
            mention = self.per_query_repeat_mention[query_id]
            orders = self.per_query_repeat_source_order[query_id]
            if len(citation) != len(mention) or len(citation) != len(orders):
                raise ValueError("同一问题的逐重复指标长度不一致")
            for order in orders:
                if len(set(order)) != len(order):
                    raise ValueError("来源顺序中的标签不能重复")
        return self


class PageRoundDecision(_AgentModel):
    round_index: int = Field(ge=1)
    chosen_query_id: str = Field(min_length=1)
    start_version_id: str = Field(min_length=1)
    round_status: str = Field(min_length=1)
    candidate_version_id: str | None = None
    verification_status: str | None = None
    before: PageMetricSnapshot
    after: PageMetricSnapshot | None = None
    decision: Literal["promoted", "rolled_back", "kept_best", "stopped", "error"]
    reason: str = Field(min_length=1)


class PageOptimizationResult(_AgentModel):
    task_id: str = Field(min_length=1)
    status: Literal[
        "no_change",
        "verified_edit",
        "no_improvement",
        "measurement_failed",
        "agent_error",
    ]
    stop_reason: str = Field(min_length=1)
    original_version: ContentVersion
    selected_version: ContentVersion
    baseline_metrics: PageMetricSnapshot
    selected_metrics: PageMetricSnapshot
    rounds: tuple[OptimizationResult, ...] = ()
    decisions: tuple[PageRoundDecision, ...] = ()
    errors: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_selection(self) -> "PageOptimizationResult":
        if self.status == "verified_edit":
            if self.selected_version == self.original_version:
                raise ValueError("页面级 verified_edit 必须选择修改过的版本")
            if not any(
                decision.decision == "promoted"
                and decision.candidate_version_id == self.selected_version.version_id
                for decision in self.decisions
            ):
                raise ValueError("页面级 verified_edit 必须来自晋升轮次")
        elif self.selected_version != self.original_version:
            raise ValueError("非 verified_edit 结果必须保留原始版本")
        return self
