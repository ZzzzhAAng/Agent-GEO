"""兼容旧导入。实现见下列模块。"""
from agentgeo.knowledge.profile import SourceRef, ProfileFact, Competitor, EntityProfile
from agentgeo.knowledge.conflicts import FactClaim, ConflictFinding, FactConflictReport
from agentgeo.question_bank.contracts import QuestionCandidate, QuestionSetCandidate

__all__ = [
    "SourceRef",
    "ProfileFact",
    "Competitor",
    "EntityProfile",
    "FactClaim",
    "ConflictFinding",
    "FactConflictReport",
    "QuestionCandidate",
    "QuestionSetCandidate",
]
