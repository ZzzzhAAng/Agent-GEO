"""兼容旧导入。实现见下列模块。"""
from agentgeo.measurement.metrics.heuristics import (
    FactualityFinding,
    FactualityResult,
    evaluate_factual_accuracy,
)

__all__ = [
    "FactualityFinding",
    "FactualityResult",
    "evaluate_factual_accuracy",
]
