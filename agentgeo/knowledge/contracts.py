"""兼容旧导入。实现见下列模块。"""
from .entities import EntityKind, EntityAlias, Entity
from .relations import EntityRelationType, EntityRelation, EntityCatalog
from .assets import AssetKind, AssetVersion, InformationAsset
from .permissions import AssetControl, EntityAction, AssetPermissions
from .facts import FactEvidence, EntityFact
from .snapshot import KnowledgeSnapshot
from .task import IntentType, IntentCluster, EntityMeasurementPlan, EntityOptimizationTask

__all__ = [
    "EntityKind",
    "EntityAlias",
    "Entity",
    "EntityRelationType",
    "EntityRelation",
    "EntityCatalog",
    "AssetKind",
    "AssetControl",
    "AssetVersion",
    "InformationAsset",
    "EntityAction",
    "AssetPermissions",
    "FactEvidence",
    "EntityFact",
    "KnowledgeSnapshot",
    "IntentType",
    "IntentCluster",
    "EntityMeasurementPlan",
    "EntityOptimizationTask",
]
