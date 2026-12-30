"""事实修订、来源摘录及证据版本。"""
from __future__ import annotations

from datetime import datetime
from typing import Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel, Fact

from .entities import _require_timezone_aware


class FactEvidence(ContractModel):
    quote: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    asset_id: str | None = None
    asset_version_id: str | None = None

    @model_validator(mode="after")
    def _validate_asset_link(self) -> Self:
        if self.asset_version_id is not None and self.asset_id is None:
            raise ValueError("证据指定资产版本时必须同时指定资产 ID")
        if self.asset_id is not None and self.asset_version_id is None:
            raise ValueError("证据指定资产时必须同时指定来源版本")
        return self


class EntityFact(ContractModel):
    """带修订号的事实；新修订追加保存，不覆盖历史。"""

    fact: Fact
    revision: int = Field(ge=1)
    recorded_at: datetime
    supersedes_revision: int | None = None
    evidence: FactEvidence

    @field_validator("recorded_at")
    @classmethod
    def _recorded_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_revision(self) -> Self:
        if self.revision == 1 and self.supersedes_revision is not None:
            raise ValueError("事实初版不能声明前序修订")
        if self.revision > 1 and self.supersedes_revision != self.revision - 1:
            raise ValueError("事实新修订必须明确衔接上一修订")
        return self
