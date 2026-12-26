"""可复用到任意 EntityProfile 的确定性评估规则。"""
from .factual_accuracy import (
    FactualityFinding,
    FactualityResult,
    evaluate_factual_accuracy,
)
from .natural_mention import (
    MentionResult,
    detect_natural_mention,
    target_terms,
)
from .recommendation import (
    RecommendationResult,
    evaluate_recommendation,
    extract_final_section,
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
