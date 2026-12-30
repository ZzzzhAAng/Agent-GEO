"""兼容旧导入。实现见下列模块。"""
from agentgeo.optimization.verification.contracts import (
    GroupVerificationStatus,
    GroupVerificationFinding,
    RollbackRecord,
    GroupVerificationResult,
)

__all__ = [
    "GroupVerificationStatus",
    "GroupVerificationFinding",
    "RollbackRecord",
    "GroupVerificationResult",
]
