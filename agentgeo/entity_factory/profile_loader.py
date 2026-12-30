"""兼容旧导入。实现见下列模块。"""
from agentgeo.knowledge.profile import (
    SourceRef,
    ProfileFact,
    Competitor,
    EntityProfile,
    WebsiteCheck,
    validate_entity_profile_document,
    check_website_accessible,
    export_entity_profile_schema,
)

__all__ = [
    "SourceRef",
    "ProfileFact",
    "Competitor",
    "EntityProfile",
    "WebsiteCheck",
    "validate_entity_profile_document",
    "check_website_accessible",
    "export_entity_profile_schema",
]
