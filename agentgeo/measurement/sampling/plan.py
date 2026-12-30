"""冻结观测用途、独立采样窗口与抽取模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from agentgeo.core import ContractModel


class SamplingWindow(ContractModel):
    batch_id: str = Field(min_length=1)
    starts_at: datetime
    ends_at: datetime

    @model_validator(mode="after")
    def _range(self) -> Self:
        if not self.starts_at.tzinfo or not self.ends_at.tzinfo or self.starts_at >= self.ends_at:
            raise ValueError("采样窗口须包含时区且结束时间晚于开始时间")
        return self


class SamplingPlan(ContractModel):
    purpose: Literal["formal", "historical_replay"] = "formal"
    baseline: SamplingWindow | None = None
    followup: SamplingWindow | None = None
    extractor_model: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _batches(self) -> Self:
        if self.purpose == "historical_replay":
            if self.baseline or self.followup:
                raise ValueError("历史回放不得占用正式采样批次")
        elif not self.baseline:
            raise ValueError("正式观测须冻结基线采样窗口")
        elif self.followup and (self.followup.batch_id == self.baseline.batch_id
                                or self.followup.starts_at < self.baseline.ends_at):
            raise ValueError("后续批次必须独立，采样窗口不得重叠或倒置")
        return self
