"""M5.4 实体/问集/评估工厂的结构化契约。"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal, Self
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _FactoryModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True
    )


def _require_http_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("必须是 http(s) URL")
    return value


class SourceRef(_FactoryModel):
    source_id: str = Field(min_length=1)
    title: str = ""
    url: str = Field(min_length=1)
    retrieved_at: date | None = None

    @field_validator("url")
    @classmethod
    def _url_must_be_http(cls, value: str) -> str:
        return _require_http_url(value)


class ProfileFact(_FactoryModel):
    fact_id: str = Field(min_length=1)
    attribute: str = Field(min_length=1)
    value: str = Field(min_length=1)
    source_ids: tuple[str, ...] = Field(min_length=1)
    review_status: str = "pending_user_confirmation"
    confidence: str = "official"
    notes: str = ""

    @field_validator("source_ids")
    @classmethod
    def _unique_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("source_ids 不能重复")
        if any(not item.strip() for item in value):
            raise ValueError("source_ids 不能含空字符串")
        return value


class Competitor(_FactoryModel):
    name: str = Field(min_length=1)
    kind: str = "competitor"
    aliases: tuple[str, ...] = ()
    website: str | None = None

    @field_validator("website")
    @classmethod
    def _website_is_url(cls, value: str | None) -> str | None:
        if value is not None:
            return _require_http_url(value)
        return value


class EntityProfile(_FactoryModel):
    """可复用的规范实体档案。

    ``facts`` 每条都必须带 source_ids；``entity_name / company / website /
    aliases / facts / competitors / sources`` 为必填。
    """

    profile_version: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    entity_name: str = Field(min_length=1)
    company: str = Field(min_length=1)
    website: str = Field(min_length=1)
    aliases: tuple[str, ...] = Field(min_length=1)
    facts: tuple[ProfileFact, ...] = Field(min_length=1)
    competitors: tuple[Competitor, ...] = Field(min_length=1)
    sources: tuple[SourceRef, ...] = Field(min_length=1)
    review_status: str = "draft"
    industry: str = ""
    as_of: date | None = None

    @field_validator("website")
    @classmethod
    def _website_is_url(cls, value: str) -> str:
        return _require_http_url(value)

    @field_validator("aliases")
    @classmethod
    def _aliases_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("aliases 不能重复")
        if any(not alias.strip() for alias in value):
            raise ValueError("aliases 不能含空字符串")
        return value

    @model_validator(mode="after")
    def _validate_cross_refs(self) -> Self:
        source_ids = [item.source_id for item in self.sources]
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("sources.source_id 不能重复")
        known_sources = set(source_ids)
        for fact in self.facts:
            unknown = set(fact.source_ids) - known_sources
            if unknown:
                raise ValueError(
                    f"事实 {fact.fact_id} 引用了不存在的来源：" + ", ".join(sorted(unknown))
                )
        fact_ids = [item.fact_id for item in self.facts]
        if len(set(fact_ids)) != len(fact_ids):
            raise ValueError("facts.fact_id 不能重复")
        comp_names = [item.name for item in self.competitors]
        if len(set(comp_names)) != len(comp_names):
            raise ValueError("competitors.name 不能重复")
        return self

    def fact(self, fact_id: str) -> ProfileFact:
        for item in self.facts:
            if item.fact_id == fact_id:
                return item
        raise KeyError(fact_id)


class QuestionCandidate(_FactoryModel):
    query_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    intent: Literal["discovery", "selection", "fact", "comparison"]
    cluster_id: str = Field(min_length=1)
    split: Literal["development", "hidden_validation"]
    metric_role: str = Field(min_length=1)
    relevant_fact_ids: tuple[str, ...] = ()
    notes: str = ""


class QuestionSetCandidate(_FactoryModel):
    question_set_version: str = Field(min_length=1)
    status: str = "draft_candidate"
    entity_id: str = Field(min_length=1)
    created_at: date
    design_basis: str = Field(min_length=1)
    target_platforms: tuple[str, ...] = ()
    n: int = Field(ge=1)
    intent_counts: dict[str, int]
    split_counts: dict[str, int]
    metric_roles: dict[str, str] = Field(default_factory=dict)
    queries: tuple[QuestionCandidate, ...] = Field(min_length=1)
    checks: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_counts(self) -> Self:
        query_ids = [item.query_id for item in self.queries]
        if len(set(query_ids)) != len(query_ids):
            raise ValueError("query_id 不能重复")
        if self.n != len(self.queries):
            raise ValueError("n 必须等于 queries 数")
        actual_intents: dict[str, int] = {}
        actual_splits: dict[str, int] = {}
        for item in self.queries:
            actual_intents[item.intent] = actual_intents.get(item.intent, 0) + 1
            actual_splits[item.split] = actual_splits.get(item.split, 0) + 1
        if self.intent_counts != actual_intents:
            raise ValueError("intent_counts 与 queries 不一致")
        if self.split_counts != actual_splits:
            raise ValueError("split_counts 与 queries 不一致")
        return self


class FactClaim(_FactoryModel):
    claim_id: str = Field(min_length=1)
    attribute: str = Field(min_length=1)
    value: str = Field(min_length=1)
    source: str = ""
    source_type: Literal[
        "official", "media", "third_party", "internal", "old_website", "answer"
    ] = "third_party"
    as_of: date | None = None
    note: str = ""


class ConflictFinding(_FactoryModel):
    finding_id: str = Field(min_length=1)
    kind: Literal[
        "numeric_conflict",
        "scope_ambiguity",
        "timeline_conflict",
    ]
    severity: Literal["high", "medium", "low"]
    attribute: str = Field(min_length=1)
    claim_ids: tuple[str, ...] = Field(min_length=2)
    source_types: tuple[str, ...] = ()
    summary: str = Field(min_length=1)
    recommended_action: str = Field(min_length=1)


class FactConflictReport(_FactoryModel):
    report_version: str = "entity-fact-conflict-v1"
    claims_checked: int = Field(ge=0)
    findings: tuple[ConflictFinding, ...] = ()
    pending_confirmation: tuple[str, ...] = ()
    summary: str = ""
