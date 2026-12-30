"""观测渠道只接收采集元数据和原始响应。模型预检与正式采样分开。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from agentgeo.measurement.contracts import SampleIdentity, VisibilitySample


@dataclass(frozen=True)
class ChannelCapabilities:
    provider: str
    search_modes: frozenset[str]
    citation_offsets: bool
    raw_replay: bool


@dataclass(frozen=True)
class ProbeResult:
    model: str
    availability: Literal["available", "unavailable", "unknown"]


class ObservationContext(SampleIdentity):
    """可信采集端提供的请求身份、归档位置和计费补充字段。"""
    received_at: datetime
    raw_ref: str = ""
    batch_id: str = ""
    request_id: str = ""
    raw_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    latency_ms: int = Field(default=0, ge=0)
    estimated_cost_cny: Decimal | None = Field(default=None, ge=0)


@runtime_checkable
class ChannelAdapter(Protocol):
    @property
    def capabilities(self) -> ChannelCapabilities: ...

    def probe(self, *, model: str) -> ProbeResult: ...

    def normalize(self, response: dict[str, Any], *, context: ObservationContext) -> VisibilitySample: ...
