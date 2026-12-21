"""自然可见度测量的原始样本契约。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from geo_platform.core import ContractModel
from geo_platform.projects import QuerySplit, VisibilityIntent
from geo_platform.providers import ArkCitation, ArkUsage


class VisibilitySample(ContractModel):
    sample_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    intent: VisibilityIntent
    split: QuerySplit
    query_text: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    requested_model: str = Field(min_length=1)
    returned_model: str = ""
    response_id: str = ""
    request_id: str = ""
    answer: str = ""
    citations: tuple[ArkCitation, ...] = ()
    web_search_called: bool = False
    web_search_items: int = Field(default=0, ge=0)
    search_queries: tuple[str, ...] = ()
    usage: ArkUsage = Field(default_factory=ArkUsage)
    estimated_cost_cny: Decimal | None = Field(default=None, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    received_at: datetime
    status: Literal["ok", "error"] = "ok"
    error: str = ""
    raw_ref: str = ""

    @field_validator("received_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("received_at 必须包含时区信息")
        return value

    @model_validator(mode="after")
    def _status(self) -> Self:
        if self.status == "ok":
            if not self.answer.strip():
                raise ValueError("有效回答不能为空")
            if self.error:
                raise ValueError("有效回答不能包含错误")
        else:
            if not self.error.strip():
                raise ValueError("错误样本必须包含错误原因")
        return self
