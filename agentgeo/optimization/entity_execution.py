"""兼容旧导入。实现见下列模块。"""
from agentgeo.optimization.execution.contracts import (
    ExecutionBatchStatus,
    ActionExecutionStatus,
    ArtifactStatus,
    ResourceUsage,
    PatchGenerationError,
    PatchProposal,
    AppliedPatch,
    EvidenceRequest,
    CorrectionTicket,
    ActionExecution,
    EntityExecutionResult,
)

__all__ = [
    "ExecutionBatchStatus",
    "ActionExecutionStatus",
    "ArtifactStatus",
    "ResourceUsage",
    "PatchGenerationError",
    "PatchProposal",
    "AppliedPatch",
    "EvidenceRequest",
    "CorrectionTicket",
    "ActionExecution",
    "EntityExecutionResult",
]
