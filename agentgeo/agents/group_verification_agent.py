"""兼容旧导入。实现见下列模块。"""
from agentgeo.agents.adapters.group_verification import SYSTEM_PROMPT, ModelGroupSemanticVerifier

__all__ = [
    "SYSTEM_PROMPT",
    "ModelGroupSemanticVerifier",
]
