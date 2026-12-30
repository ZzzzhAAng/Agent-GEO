"""兼容旧版档案与问集导入。新代码使用 knowledge 和 question_bank。"""
from agentgeo.knowledge.profile import (
    Competitor,
    EntityProfile,
    ProfileFact,
    SourceRef,
    WebsiteCheck,
    check_website_accessible,
    export_entity_profile_schema,
    validate_entity_profile_document,
)
from agentgeo.knowledge.conflicts import (
    ConflictFinding,
    FactClaim,
    FactConflictReport,
    check_fact_conflicts,
)
from agentgeo.question_bank import (
    QuestionCandidate,
    QuestionSetCandidate,
    apply_review_decisions,
    create_review_queue,
    generate_question_set,
    generate_question_set_with_llm,
    save_question_set_candidate,
)

__all__ = [
    "Competitor",
    "EntityProfile",
    "ProfileFact",
    "SourceRef",
    "WebsiteCheck",
    "check_website_accessible",
    "export_entity_profile_schema",
    "validate_entity_profile_document",
    "ConflictFinding",
    "FactClaim",
    "FactConflictReport",
    "check_fact_conflicts",
    "QuestionCandidate",
    "QuestionSetCandidate",
    "apply_review_decisions",
    "create_review_queue",
    "generate_question_set",
    "generate_question_set_with_llm",
    "save_question_set_candidate",
]
