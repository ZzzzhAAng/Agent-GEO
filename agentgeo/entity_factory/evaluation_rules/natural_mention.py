"""兼容旧导入。实现见下列模块。"""
from agentgeo.measurement.metrics.heuristics import MentionResult, target_terms, detect_natural_mention

__all__ = [
    "MentionResult",
    "target_terms",
    "detect_natural_mention",
]
