"""兼容旧导入。实现见下列模块。"""
from agentgeo.measurement.evidence.parsing import (
    AssessmentLike,
    ClaimObservationLike,
    ParsedEvidence,
    EvidenceParsingService,
)

__all__ = [
    "AssessmentLike",
    "ClaimObservationLike",
    "ParsedEvidence",
    "EvidenceParsingService",
]
