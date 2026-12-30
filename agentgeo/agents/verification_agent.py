"""兼容旧导入。实现见下列模块。"""
from agentgeo.agents.verification import SYSTEM_PROMPT, VerificationAgent
from agentgeo.optimization.verification.fact_checks import SENSITIVE_CLAIMS, UNIVERSAL_SCOPE_TERMS

__all__ = [
    "SYSTEM_PROMPT",
    "VerificationAgent",
    "SENSITIVE_CLAIMS",
    "UNIVERSAL_SCOPE_TERMS",
]
