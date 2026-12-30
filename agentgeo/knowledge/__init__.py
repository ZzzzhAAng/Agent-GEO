"""实体、事实、资产与授权的冻结契约。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.knowledge.entities": ("EntityKind", "EntityAlias", "Entity"),
    "agentgeo.knowledge.relations": ("EntityRelationType", "EntityRelation", "EntityCatalog"),
    "agentgeo.knowledge.assets": ("AssetKind", "AssetVersion", "InformationAsset"),
    "agentgeo.knowledge.permissions": (
        "AssetControl", "EntityAction", "AssetPermissions", "AssetModificationDenied",
        "require_editable_asset", "controlled_model_content", "model_task_view",
    ),
    "agentgeo.knowledge.facts": ("FactEvidence", "EntityFact"),
    "agentgeo.knowledge.snapshot": ("KnowledgeSnapshot",),
    "agentgeo.knowledge.task": (
        "IntentType", "IntentCluster", "EntityMeasurementPlan", "EntityOptimizationTask",
    ),
    "agentgeo.knowledge.profile": (
        "SourceRef", "ProfileFact", "Competitor", "EntityProfile", "WebsiteCheck",
        "validate_entity_profile_document", "check_website_accessible",
        "export_entity_profile_schema",
    ),
    "agentgeo.knowledge.conflicts": (
        "FactClaim", "ConflictFinding", "FactConflictReport", "check_fact_conflicts",
    ),
})
