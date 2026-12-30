"""兼容旧导入。实现见下列模块。"""
from .metrics.policy import (
    MetricKind,
    MetricDefinition,
    METRICS,
    NATURAL_METRICS,
    NATURAL_JUDGE_VERSION,
    is_entity_metric,
)

__all__ = [
    "MetricKind",
    "MetricDefinition",
    "METRICS",
    "NATURAL_METRICS",
    "NATURAL_JUDGE_VERSION",
    "is_entity_metric",
]
