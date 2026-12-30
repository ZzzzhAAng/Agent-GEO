"""问题、候选问集和初始指标角色。"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from agentgeo.core import ContractModel


METRIC_ROLES = {
    "discovery": "natural_mention",
    "selection": "supported_recommendation",
    "fact": "factual_accuracy",
    "comparison": "competitor_comparison",
}


class QuestionCandidate(ContractModel):
    query_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    intent: Literal["discovery", "selection", "fact", "comparison"]
    cluster_id: str = Field(min_length=1)
    split: Literal["development", "hidden_validation"]
    metric_role: str = Field(min_length=1)
    relevant_fact_ids: tuple[str, ...] = ()
    notes: str = ""


class QuestionSetCandidate(ContractModel):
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
