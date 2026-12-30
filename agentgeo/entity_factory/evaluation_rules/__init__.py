"""旧版初筛接口。实现位于 measurement.metrics.heuristics。"""
from agentgeo.measurement.metrics.heuristics import (
    FactualityFinding,
    FactualityResult,
    MentionResult,
    RecommendationResult,
    detect_natural_mention,
    evaluate_factual_accuracy,
    evaluate_recommendation,
    extract_final_section,
    target_terms,
)

__all__ = [
    "FactualityFinding",
    "FactualityResult",
    "MentionResult",
    "RecommendationResult",
    "detect_natural_mention",
    "evaluate_factual_accuracy",
    "evaluate_recommendation",
    "extract_final_section",
    "target_terms",
]
