"""兼容旧导入。实现见下列模块。"""
from .evidence.claim_checks import ClaimCheck, check_target_claims

__all__ = [
    "ClaimCheck",
    "check_target_claims",
]
