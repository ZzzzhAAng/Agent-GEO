"""M0.2 冻结的协议、工具白名单与基础指标定义。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


PROTOCOL_VERSION = "m0.2-v1"
BASELINE_DATASET_VERSION = "chinese-smoke-frozen-v1"
ALLOWED_TOOLS = frozenset(
    {
        "entity_injection",
        "bluf_optimization",
        "structure_optimization",
        "data_serialization",
        "intent_realignment",
    }
)


@dataclass(frozen=True)
class MetricDefinition:
    metric_id: str
    numerator: str
    denominator: str
    missing_policy: str


BASELINE_METRICS: Mapping[str, MetricDefinition] = MappingProxyType(
    {
        "citation_rate": MetricDefinition(
            metric_id="citation_rate",
            numerator="target_cited_samples",
            denominator="valid_samples",
            missing_policy="有效样本数为 0 时返回空值，不记为 0",
        ),
        "target_mentioned_rate": MetricDefinition(
            metric_id="target_mentioned_rate",
            numerator="target_mentioned_samples",
            denominator="valid_samples",
            missing_policy="有效样本数为 0 时返回空值，不记为 0",
        ),
        "valid_sample_rate": MetricDefinition(
            metric_id="valid_sample_rate",
            numerator="valid_samples",
            denominator="planned_samples",
            missing_policy="计划样本数为 0 时返回空值",
        ),
    }
)
