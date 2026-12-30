"""产品归属、品牌和版本关系及目录校验。"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel

from .entities import Entity, EntityKind, _require_timezone_aware


class EntityRelationType(str, Enum):
    OWNS_BRAND = "owns_brand"
    OFFERS_PRODUCT = "offers_product"
    HAS_VERSION = "has_version"
    RELATED_TO = "related_to"


class EntityRelation(ContractModel):
    relation_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    relation_type: EntityRelationType


_RELATION_KINDS: dict[EntityRelationType, tuple[frozenset[EntityKind], frozenset[EntityKind]]] = {
    EntityRelationType.OWNS_BRAND: (
        frozenset({EntityKind.COMPANY}),
        frozenset({EntityKind.BRAND}),
    ),
    EntityRelationType.OFFERS_PRODUCT: (
        frozenset({EntityKind.COMPANY, EntityKind.BRAND}),
        frozenset({EntityKind.PRODUCT}),
    ),
    EntityRelationType.HAS_VERSION: (
        frozenset({EntityKind.PRODUCT}),
        frozenset({EntityKind.VERSION}),
    ),
    EntityRelationType.RELATED_TO: (
        frozenset(EntityKind),
        frozenset(EntityKind),
    ),
}


class EntityCatalog(ContractModel):
    snapshot_id: str = Field(min_length=1)
    captured_at: datetime
    entities: tuple[Entity, ...] = Field(min_length=1)
    relations: tuple[EntityRelation, ...] = ()

    @field_validator("captured_at")
    @classmethod
    def _captured_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_catalog(self) -> Self:
        by_id = {entity.entity_id: entity for entity in self.entities}
        if len(by_id) != len(self.entities):
            raise ValueError("实体 ID 不能重复；同名实体必须使用不同 ID")
        relation_ids = [relation.relation_id for relation in self.relations]
        if len(set(relation_ids)) != len(relation_ids):
            raise ValueError("实体关系 ID 不能重复")
        edges = {(relation.relation_type, relation.source_id, relation.target_id) for relation in self.relations}
        if len(edges) != len(self.relations):
            raise ValueError("实体关系不能重复")
        adjacency: dict[str, list[str]] = {entity_id: [] for entity_id in by_id}
        for relation in self.relations:
            source = by_id.get(relation.source_id)
            target = by_id.get(relation.target_id)
            if source is None or target is None:
                raise ValueError("实体关系引用了不存在的实体")
            if relation.source_id == relation.target_id:
                raise ValueError("实体不能与自身建立关系")
            allowed_source, allowed_target = _RELATION_KINDS[
                relation.relation_type
            ]
            if source.kind not in allowed_source or target.kind not in allowed_target:
                raise ValueError(
                    f"关系类型 {relation.relation_type.value} 不允许 "
                    f"{source.kind.value} -> {target.kind.value}"
                )
            adjacency[relation.source_id].append(relation.target_id)
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(entity_id: str) -> None:
            if entity_id in visiting:
                raise ValueError("实体关系不能形成环")
            if entity_id in visited:
                return
            visiting.add(entity_id)
            for child in adjacency[entity_id]:
                visit(child)
            visiting.remove(entity_id)
            visited.add(entity_id)

        for entity_id in adjacency:
            visit(entity_id)
        return self

    def entity(self, entity_id: str) -> Entity:
        try:
            return next(
                item for item in self.entities if item.entity_id == entity_id
            )
        except StopIteration:
            raise KeyError(f"未知实体：{entity_id}") from None

    def resolve_alias(
        self, text: str, *, kind: EntityKind | None = None
    ) -> tuple[Entity, ...]:
        """返回全部名称/别名命中项；多项表示歧义，不擅自选企业。"""
        return tuple(
            entity
            for entity in self.entities
            if (kind is None or entity.kind == kind) and entity.matches(text)
        )
