"""兼容旧导入。实现见下列模块。"""
from agentgeo.knowledge.conflicts import (
    FactClaim,
    ConflictFinding,
    FactConflictReport,
    check_fact_conflicts,
)

__all__ = [
    "FactClaim",
    "ConflictFinding",
    "FactConflictReport",
    "check_fact_conflicts",
]
