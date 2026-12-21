"""企业实体信息优化的不可变知识快照。

实体用稳定 ID 标识，名称和别名只负责检索；同名名称不会合并两个实体。
事实修订和资产版本均保留历史，运行时只从当前修订中选取已批准且公开、
在任务基准日有效的事实。网页不是必备资产，任务可以没有网页。
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from html.parser import HTMLParser
import re
from typing import Self

from pydantic import Field, field_validator, model_validator

from geo_platform.core import (
    BudgetLimits,
    ContractModel,
    Fact,
    FactReviewStatus,
    FactVisibility,
    QueryItem,
    sha256_text,
)


def _require_timezone_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return value


class EntityKind(str, Enum):
    COMPANY = "company"
    BRAND = "brand"
    PRODUCT = "product"
    VERSION = "version"


class EntityRelationType(str, Enum):
    OWNS_BRAND = "owns_brand"
    OFFERS_PRODUCT = "offers_product"
    HAS_VERSION = "has_version"
    RELATED_TO = "related_to"


class AssetKind(str, Enum):
    WEBPAGE = "webpage"
    FAQ = "faq"
    HELP_PAGE = "help_page"
    PRODUCT_MANUAL = "product_manual"
    THIRD_PARTY = "third_party"
    OTHER = "other"


class AssetControl(str, Enum):
    OWNED_EDITABLE = "owned_editable"
    OWNED_READ_ONLY = "owned_read_only"
    EXTERNAL_READ_ONLY = "external_read_only"


class IntentType(str, Enum):
    DISCOVERY = "discovery"
    FACT = "fact"
    SELECTION = "selection"


class EntityAction(str, Enum):
    COLLECT_EVIDENCE = "collect_evidence"
    EDIT_EXISTING_ASSET = "edit_existing_asset"
    CREATE_ASSET = "create_asset"
    EXTERNAL_CORRECTION = "external_correction"
    OBSERVE = "observe"


def _normalized_name(value: str) -> str:
    return " ".join(value.split()).casefold()


class EntityAlias(ContractModel):
    text: str = Field(min_length=1)


class Entity(ContractModel):
    entity_id: str = Field(min_length=1)
    kind: EntityKind
    canonical_name: str = Field(min_length=1)
    aliases: tuple[EntityAlias, ...] = ()

    @model_validator(mode="after")
    def _validate_aliases(self) -> Self:
        names = [_normalized_name(self.canonical_name)]
        for alias in self.aliases:
            normalized = _normalized_name(alias.text)
            if normalized in names:
                raise ValueError("同一实体的规范名和别名不能重复")
            names.append(normalized)
        return self

    def matches(self, text: str) -> bool:
        target = _normalized_name(text)
        return target == _normalized_name(self.canonical_name) or any(
            target == _normalized_name(alias.text) for alias in self.aliases
        )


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


class AssetVersion(ContractModel):
    version_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime
    published_at: date | None = None

    @field_validator("captured_at")
    @classmethod
    def _captured_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_hash(self) -> Self:
        if self.content_sha256 != sha256_text(self.content):
            raise ValueError("content_sha256 与资产正文不一致")
        return self

    @classmethod
    def create(
        cls,
        *,
        version_id: str,
        content: str,
        captured_at: datetime,
        published_at: date | None = None,
    ) -> Self:
        return cls(
            version_id=version_id,
            content=content,
            content_sha256=sha256_text(content.strip()),
            captured_at=captured_at,
            published_at=published_at,
        )


class InformationAsset(ContractModel):
    asset_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: AssetKind
    control: AssetControl
    visibility: FactVisibility = FactVisibility.PUBLIC
    subject_entity_ids: tuple[str, ...] = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    source_url: str | None = None
    versions: tuple[AssetVersion, ...] = Field(min_length=1)
    active_version_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_asset(self) -> Self:
        if len(set(self.subject_entity_ids)) != len(self.subject_entity_ids):
            raise ValueError("资产关联的实体 ID 不能重复")
        if len(set(self.fact_ids)) != len(self.fact_ids):
            raise ValueError("资产关联的事实 ID 不能重复")
        version_ids = [version.version_id for version in self.versions]
        if len(set(version_ids)) != len(version_ids):
            raise ValueError("资产版本 ID 不能重复")
        if self.active_version_id not in version_ids:
            raise ValueError("active_version_id 必须指向本资产的版本")
        return self

    @property
    def editable(self) -> bool:
        return self.control == AssetControl.OWNED_EDITABLE

    @property
    def active_version(self) -> AssetVersion:
        return next(
            version
            for version in self.versions
            if version.version_id == self.active_version_id
        )


class FactEvidence(ContractModel):
    quote: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    asset_id: str | None = None
    asset_version_id: str | None = None

    @model_validator(mode="after")
    def _validate_asset_link(self) -> Self:
        if self.asset_version_id is not None and self.asset_id is None:
            raise ValueError("证据指定资产版本时必须同时指定资产 ID")
        if self.asset_id is not None and self.asset_version_id is None:
            raise ValueError("证据指定资产时必须同时指定来源版本")
        return self


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data)


def _normalized_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _visible_text(value: str) -> str:
    parser = _VisibleText()
    parser.feed(value)
    parser.close()
    return _normalized_text(" ".join(parser.parts))


class EntityFact(ContractModel):
    """带修订号的事实；新修订追加保存，不覆盖历史。"""

    fact: Fact
    revision: int = Field(ge=1)
    recorded_at: datetime
    supersedes_revision: int | None = None
    evidence: FactEvidence

    @field_validator("recorded_at")
    @classmethod
    def _recorded_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_revision(self) -> Self:
        if self.revision == 1 and self.supersedes_revision is not None:
            raise ValueError("事实初版不能声明前序修订")
        if self.revision > 1 and self.supersedes_revision != self.revision - 1:
            raise ValueError("事实新修订必须明确衔接上一修订")
        return self


class KnowledgeSnapshot(ContractModel):
    snapshot_id: str = Field(min_length=1)
    captured_at: datetime
    catalog: EntityCatalog
    facts: tuple[EntityFact, ...] = ()
    assets: tuple[InformationAsset, ...] = ()

    @field_validator("captured_at")
    @classmethod
    def _captured_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> Self:
        entities = {
            entity.entity_id: entity for entity in self.catalog.entities
        }
        assets = {asset.asset_id: asset for asset in self.assets}
        if len(assets) != len(self.assets):
            raise ValueError("资产 ID 不能重复")
        version_ids: set[str] = set()
        for asset in self.assets:
            unknown_subjects = set(asset.subject_entity_ids) - set(entities)
            if unknown_subjects:
                raise ValueError(
                    "资产引用了不存在的实体：" + ", ".join(sorted(unknown_subjects))
                )
            for version in asset.versions:
                if version.version_id in version_ids:
                    raise ValueError("资产版本 ID 必须跨资产唯一")
                version_ids.add(version.version_id)
        facts_by_id: dict[str, list[EntityFact]] = {}
        for record in self.facts:
            if record.fact.entity_id not in entities:
                raise ValueError(
                    f"事实 {record.fact.fact_id} 引用了不存在的实体"
                )
            facts_by_id.setdefault(record.fact.fact_id, []).append(record)
            evidence = record.evidence
            if evidence.asset_id is not None:
                asset = assets.get(evidence.asset_id)
                if asset is None:
                    raise ValueError(
                        f"事实 {record.fact.fact_id} 的证据引用了不存在的资产"
                    )
                version = next(
                    (
                        item
                        for item in asset.versions
                        if item.version_id == evidence.asset_version_id
                    ),
                    None,
                )
                if version is None:
                    raise ValueError(
                        f"事实 {record.fact.fact_id} 的证据版本不属于指定资产"
                    )
                quote = _normalized_text(evidence.quote)
                if (
                    quote not in _normalized_text(version.content)
                    and quote not in _visible_text(version.content)
                ):
                    raise ValueError(
                        f"事实 {record.fact.fact_id} 的证据摘录不在指定资产版本中"
                    )
        for fact_id, revisions in facts_by_id.items():
            ordered = sorted(revisions, key=lambda item: item.revision)
            if [item.revision for item in ordered] != list(
                range(1, len(ordered) + 1)
            ):
                raise ValueError(
                    f"事实 {fact_id} 的修订历史不连续，不能覆盖或跳过历史版本"
                )
            for previous, current in zip(ordered, ordered[1:]):
                if current.fact.entity_id != previous.fact.entity_id:
                    raise ValueError(f"事实 {fact_id} 修订不能更换主体实体")
        all_fact_ids = set(facts_by_id)
        for asset in self.assets:
            unknown_facts = set(asset.fact_ids) - all_fact_ids
            if unknown_facts:
                raise ValueError(
                    f"资产 {asset.asset_id} 引用了不存在的事实："
                    + ", ".join(sorted(unknown_facts))
                )
        return self

    def entity(self, entity_id: str) -> Entity:
        return self.catalog.entity(entity_id)

    def asset(self, asset_id: str) -> InformationAsset:
        try:
            return next(
                asset for asset in self.assets if asset.asset_id == asset_id
            )
        except StopIteration:
            raise KeyError(f"未知信息资产：{asset_id}") from None

    def current_fact_records(self) -> tuple[EntityFact, ...]:
        latest: dict[str, EntityFact] = {}
        for record in self.facts:
            existing = latest.get(record.fact.fact_id)
            if existing is None or record.revision > existing.revision:
                latest[record.fact.fact_id] = record
        return tuple(latest.values())

    def approved_public_facts(
        self,
        *,
        as_of: date,
        entity_ids: tuple[str, ...] | None = None,
    ) -> tuple[Fact, ...]:
        """供生成侧使用的有效事实；非公开、未批准和过期项不出现。"""
        allowed = set(entity_ids) if entity_ids is not None else None
        selected: list[Fact] = []
        for record in self.current_fact_records():
            fact = record.fact
            if allowed is not None and fact.entity_id not in allowed:
                continue
            if fact.review_status != FactReviewStatus.APPROVED:
                continue
            if fact.visibility != FactVisibility.PUBLIC:
                continue
            if fact.effective_from is not None and fact.effective_from > as_of:
                continue
            if fact.effective_to is not None and fact.effective_to < as_of:
                continue
            selected.append(fact)
        return tuple(selected)


class IntentCluster(ContractModel):
    cluster_id: str = Field(min_length=1)
    intent: IntentType
    queries: tuple[QueryItem, ...] = Field(min_length=1)


class EntityMeasurementPlan(ContractModel):
    plan_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    query_version: str = Field(min_length=1)
    channel_refs: tuple[str, ...] = Field(min_length=1)
    repeats: int = Field(ge=1, le=10)

    @model_validator(mode="after")
    def _validate_refs(self) -> Self:
        if any(not item.strip() for item in self.channel_refs):
            raise ValueError("测量渠道引用不能为空")
        if len(set(self.channel_refs)) != len(self.channel_refs):
            raise ValueError("测量渠道引用不能重复")
        return self


class EntityOptimizationTask(ContractModel):
    task_id: str = Field(min_length=1)
    snapshot: KnowledgeSnapshot
    intent_clusters: tuple[IntentCluster, ...] = Field(min_length=1)
    measurement_plan: EntityMeasurementPlan
    business_objectives: tuple[str, ...] = Field(min_length=1)
    allowed_actions: frozenset[EntityAction] = Field(min_length=1)
    authorized_asset_ids: tuple[str, ...] = ()
    budget: BudgetLimits
    as_of: date

    @field_validator("business_objectives")
    @classmethod
    def _validate_objectives(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("业务目标不能包含空字符串")
        if len(set(value)) != len(value):
            raise ValueError("业务目标不能重复")
        return value

    @model_validator(mode="after")
    def _validate_task(self) -> Self:
        cluster_ids = [cluster.cluster_id for cluster in self.intent_clusters]
        if len(set(cluster_ids)) != len(cluster_ids):
            raise ValueError("意图簇 ID 不能重复")
        query_ids = [
            query.query_id
            for cluster in self.intent_clusters
            for query in cluster.queries
        ]
        if len(set(query_ids)) != len(query_ids):
            raise ValueError("问题 ID 不能跨意图簇重复")
        if len(set(self.authorized_asset_ids)) != len(self.authorized_asset_ids):
            raise ValueError("授权修改的资产 ID 不能重复")
        for asset_id in self.authorized_asset_ids:
            try:
                asset = self.snapshot.asset(asset_id)
            except KeyError as exc:
                raise ValueError(
                    f"授权修改的资产不在冻结快照中：{asset_id}"
                ) from exc
            if not asset.editable:
                raise ValueError(
                    f"资产 {asset_id} 无编辑权，不能列入授权修改范围"
                )
            if EntityAction.EDIT_EXISTING_ASSET not in self.allowed_actions:
                raise ValueError(
                    "任务授权了现有资产修改，但未允许 edit_existing_asset 动作"
                )
        return self

    def facts_for_generation(self) -> tuple[Fact, ...]:
        """只返回截至任务基准日仍有效的已批准公开事实。"""
        return self.snapshot.approved_public_facts(as_of=self.as_of)
