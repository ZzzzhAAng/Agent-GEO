"""跨渠道原答、引文位置、搜索信号与用量。样本保留历史序列化字段。"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel, sha256_text
from agentgeo.projects import QuerySplit, VisibilityIntent

from .evidence.observation import ObservedAnswer


class Citation(ContractModel):
    url: str = ""
    title: str = ""
    start_index: int | None = None
    end_index: int | None = None


class ObservationUsage(ContractModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    web_search_requests: int = Field(default=0, ge=0)


def raw_response_sha256(response: dict) -> str:
    """对含原始响应身份的完整对象取指纹。回答正文相同不代表同一次请求。"""
    return sha256_text(json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))


class SampleIdentity(ContractModel):
    sample_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    intent: VisibilityIntent
    split: QuerySplit
    query_text: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    channel_id: str | None = None
    configuration_version: str | None = None
    query_version: str | None = None
    repeat: int = Field(default=1, ge=1)
    search_mode: Literal["auto", "required", "disabled"] | None = None
    requested_model: str = Field(min_length=1)


class VisibilitySample(SampleIdentity):
    returned_model: str = ""
    response_id: str = ""
    request_id: str = ""
    answer: str = ""
    citations: tuple[Citation, ...] = ()
    web_search_called: bool = False
    web_search_items: int = Field(default=0, ge=0)
    search_queries: tuple[str, ...] = ()
    usage: ObservationUsage = Field(default_factory=ObservationUsage)
    estimated_cost_cny: Decimal | None = Field(default=None, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    received_at: datetime
    status: Literal["ok", "error"] = "ok"
    error: str = ""
    raw_ref: str = ""
    batch_id: str = ""
    raw_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    zero_usage_confirmed: bool = False

    @field_validator("received_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("received_at 必须包含时区信息")
        return value

    @model_validator(mode="after")
    def _status(self) -> Self:
        if self.zero_usage_confirmed and (
            self.status != "error" or self.web_search_called or self.estimated_cost_cny
            or self.usage.total_tokens or self.usage.input_tokens or self.usage.output_tokens
        ):
            raise ValueError("零用量确认仅适用于无计费用量的失败记录")
        if self.status == "ok":
            if not self.answer.strip():
                raise ValueError("有效回答不能为空")
            if self.error:
                raise ValueError("有效回答不能包含错误")
        else:
            if not self.error.strip():
                raise ValueError("错误样本必须包含错误原因")
        return self

    def as_observation(self) -> ObservedAnswer:
        return ObservedAnswer(
            answer_id=self.sample_id, query_id=self.query_id, query_text=self.query_text,
            status=self.status, answer_text=self.answer, error=self.error,
            cited_source_ids=tuple(dict.fromkeys(c.url for c in self.citations if c.url))
                             if self.status == "ok" else (),
            extractor_version="mention-only-v1",
        )

    def bind_citations(self, answer: ObservedAnswer) -> ObservedAnswer:
        """只将完整落在一条断言内的真实引文区间关联给该断言。关联不代表支持。"""
        if (answer.answer_id != self.sample_id or answer.answer_text != self.answer
                or answer.query_id != self.query_id or answer.query_text != self.query_text):
            raise ValueError("断言与观测正文不匹配")
        links = {claim.claim_id: [] for claim in answer.claims}
        for citation in self.citations:
            start, end = citation.start_index, citation.end_index
            if start is None or end is None or not 0 <= start < end <= len(self.answer) or not citation.url:
                continue
            matches = [claim for claim in answer.claims if claim.start <= start and end <= claim.end]
            if len(matches) == 1:
                links[matches[0].claim_id].append(citation.url)
        return answer.model_copy(update={"claims": tuple(
            c.model_copy(update={"cited_source_ids": tuple(dict.fromkeys(links[c.claim_id]))})
            for c in answer.claims
        )})
