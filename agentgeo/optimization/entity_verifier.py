"""兼容旧导入。实现见下列模块。"""
from agentgeo.optimization.verification.contracts import GroupSemanticVerifier
from agentgeo.optimization.verification.verifier import EntityGroupVerifier

__all__ = [
    "GroupSemanticVerifier",
    "EntityGroupVerifier",
]
