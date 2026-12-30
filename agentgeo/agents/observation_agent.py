"""兼容旧导入。实现见下列模块。"""
from agentgeo.agents.adapters.observation import EXTRACTOR_VERSION, SYSTEM_PROMPT, ClaimObservationAgent

__all__ = [
    "EXTRACTOR_VERSION",
    "SYSTEM_PROMPT",
    "ClaimObservationAgent",
]
