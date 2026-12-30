"""兼容旧导入。实现见下列模块。"""
from agentgeo.measurement.metrics.heuristics import (
    RECOMMENDATION_TERMS,
    RecommendationResult,
    extract_final_section,
    evaluate_recommendation,
)

__all__ = [
    "RECOMMENDATION_TERMS",
    "RecommendationResult",
    "extract_final_section",
    "evaluate_recommendation",
]
