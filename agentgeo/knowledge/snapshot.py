"""冻结实体目录、事实和资产，按时点选择可用事实。"""
from __future__ import annotations

import re
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel, Fact, FactReviewStatus, FactVisibility

from .assets import InformationAsset
from .entities import Entity, _require_timezone_aware
from .facts import EntityFact
from .relations import EntityCatalog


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
            if not asset.readable:
                raise ValueError(f"资产 {asset.asset_id} 未授权读取，不能纳入知识快照")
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
        internal_ids = {
            record.fact.fact_id for record in self.current_fact_records()
            if record.fact.visibility == FactVisibility.INTERNAL
        }
        for asset in self.assets:
            if asset.public_readable and internal_ids.intersection(asset.fact_ids):
                raise ValueError(f"公开资产 {asset.asset_id} 不能绑定内部事实")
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

    def evidence_assets(self, record: EntityFact) -> tuple[InformationAsset, ...]:
        """显式证据和同源链接同时受限，缺少资产 ID 不能绕过来源策略。"""
        ref = record.fact.source_ref.partition("#")[0].rstrip("/")
        return tuple(
            asset for asset in self.assets
            if asset.asset_id == record.evidence.asset_id
            or asset.asset_id == ref
            or (asset.source_url and ref and asset.source_url.partition("#")[0].rstrip("/") == ref)
        )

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
            if any(not asset.public_evidence for asset in self.evidence_assets(record)):
                continue
            if fact.effective_from is not None and fact.effective_from > as_of:
                continue
            if fact.effective_to is not None and fact.effective_to < as_of:
                continue
            selected.append(fact)
        return tuple(selected)
