"""实体缺口、原文证据和诊断结果契约。"""
from __future__ import annotations

from enum import Enum
from typing import Literal, Self

from pydantic import Field, model_validator

from agentgeo.core import ContractModel


class GapCategory(str, Enum):
    PRODUCT_NOT_MENTIONED = "product_not_mentioned"
    RECOMMENDATION_MISSING = "recommendation_missing"
    RECOMMENDATION_UNVERIFIED = "recommendation_unverified"
    CLAIM_REVIEW = "claim_review"
    ENTITY_CONFUSION = "entity_confusion"
    FACT_OMISSION = "fact_omission"
    FACT_ERROR = "fact_error"
    SCENARIO_DIFFERENCE = "scenario_difference"
    COMPETITOR_DIFFERENCE = "competitor_difference"
    SOURCE_CONFLICT = "source_conflict"
    RETRIEVAL_OMISSION = "retrieval_omission"
    CONTEXT_TRUNCATION = "context_truncation"
    UNKNOWN = "unknown"


class GapEvidenceKind(str, Enum):
    AUTHORITATIVE_FACT = "authoritative_fact"
    ANSWER_SPAN = "answer_span"
    ASSET_CHUNK = "asset_chunk"
    RETRIEVED_SNIPPET = "retrieved_snippet"


class GapEvidence(ContractModel):
    kind: GapEvidenceKind
    ref_id: str = Field(min_length=1)
    asset_id: str | None = None
    asset_version_id: str | None = None
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    rank: int | None = Field(default=None, ge=1)
    chunk_start: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    visible_chars: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    excerpt: str = ""

    @model_validator(mode="after")
    def _validate_span(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("证据区间必须同时提供开始和结束位置")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("证据结束位置必须晚于开始位置")
        return self


class EntityGap(ContractModel):
    gap_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    answer_id: str = Field(min_length=1)
    category: GapCategory
    fact_ids: tuple[str, ...] = ()
    claim_ids: tuple[str, ...] = ()
    chunk_ids: tuple[str, ...] = ()
    observation: str = Field(min_length=1)
    causal_hypothesis: str = Field(min_length=1)
    verification_method: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    requires_human_review: bool
    actionable: bool
    evidence: tuple[GapEvidence, ...] = ()

    @model_validator(mode="after")
    def _validate_gap(self) -> Self:
        if self.actionable and self.requires_human_review:
            raise ValueError("待人工复核的差距不能直接标记为可行动")
        if self.actionable and self.category in {
            GapCategory.PRODUCT_NOT_MENTIONED,
            GapCategory.RECOMMENDATION_MISSING,
            GapCategory.RECOMMENDATION_UNVERIFIED,
            GapCategory.CLAIM_REVIEW,
            GapCategory.ENTITY_CONFUSION,
            GapCategory.SCENARIO_DIFFERENCE,
            GapCategory.COMPETITOR_DIFFERENCE,
            GapCategory.UNKNOWN,
        }:
            raise ValueError("该差距类型在证据充分前不能直接行动")
        return self


class DiagnosisStatus(str, Enum):
    COMPLETE = "complete"
    NEEDS_REVIEW = "needs_review"
    MEASUREMENT_FAILED = "measurement_failed"


class DiagnosisResult(ContractModel):
    measurement_mode: Literal["sandbox", "natural"] = "sandbox"
    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    status: DiagnosisStatus
    gaps: tuple[EntityGap, ...] = ()
    actionable_gap_ids: tuple[str, ...] = ()
    review_reasons: tuple[str, ...] = ()
    measurement_error: str = ""

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        gap_ids = {gap.gap_id for gap in self.gaps}
        if not set(self.actionable_gap_ids) <= gap_ids:
            raise ValueError("actionable_gap_ids 必须来自当前差距")
        expected = tuple(gap.gap_id for gap in self.gaps if gap.actionable)
        if self.actionable_gap_ids != expected:
            raise ValueError("actionable_gap_ids 必须与差距的行动标记一致")
        if self.status == DiagnosisStatus.MEASUREMENT_FAILED and self.gaps:
            raise ValueError("测量失败不能产生可改稿差距")
        return self
