"""兼容旧导入。实现见下列模块。"""
from .metrics.paired import (
    MetricFunction,
    MeasurementDataError,
    SampleObservation,
    canonicalize_observations,
    citation_metric,
    mention_metric,
    question_weighted_summary,
    paired_comparison,
)

__all__ = [
    "MetricFunction",
    "MeasurementDataError",
    "SampleObservation",
    "canonicalize_observations",
    "citation_metric",
    "mention_metric",
    "question_weighted_summary",
    "paired_comparison",
]
