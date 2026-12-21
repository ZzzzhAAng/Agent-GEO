from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

from pydantic import ValidationError

from geo_platform.core import (
    BudgetLimits,
    Fact,
    FactReviewStatus,
    FactVisibility,
    QueryItem,
)
from geo_platform.knowledge import (
    AssetControl,
    AssetKind,
    AssetModificationDenied,
    AssetVersion,
    Entity,
    EntityAction,
    EntityAlias,
    EntityCatalog,
    EntityFact,
    EntityKind,
    EntityMeasurementPlan,
    EntityOptimizationTask,
    EntityRelation,
    EntityRelationType,
    FactEvidence,
    InformationAsset,
    IntentCluster,
    IntentType,
    KnowledgeSnapshot,
    require_editable_asset,
)


NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _fact(
    fact_id: str,
    *,
    subject: str = "p1",
    value: str = "支持私有化部署",
    review_status: FactReviewStatus = FactReviewStatus.APPROVED,
    visibility: FactVisibility = FactVisibility.PUBLIC,
    effective_from: date | None = date(2025, 1, 1),
    effective_to: date | None = date(2026, 12, 31),
) -> Fact:
    approved = review_status == FactReviewStatus.APPROVED
    return Fact(
        fact_id=fact_id,
        entity_id=subject,
        attribute="部署方式",
        value=value,
        source_ref="approved-source",
        effective_from=effective_from,
        effective_to=effective_to,
        review_status=review_status,
        visibility=visibility,
        reviewed_by="reviewer" if approved else None,
        reviewed_at=NOW if approved else None,
    )


def _catalog() -> EntityCatalog:
    return EntityCatalog(
        snapshot_id="catalog-v1",
        captured_at=NOW,
        entities=(
            Entity(
                entity_id="company",
                kind=EntityKind.COMPANY,
                canonical_name="云衡科技",
                aliases=(EntityAlias(text="云衡"),),
            ),
            Entity(
                entity_id="brand1",
                kind=EntityKind.BRAND,
                canonical_name="云衡",
            ),
            Entity(
                entity_id="brand2",
                kind=EntityKind.BRAND,
                canonical_name="云舟",
            ),
            Entity(
                entity_id="p1",
                kind=EntityKind.PRODUCT,
                canonical_name="云帆",
                aliases=(EntityAlias(text="云帆ERP"),),
            ),
            Entity(
                entity_id="p2",
                kind=EntityKind.PRODUCT,
                canonical_name="云帆",
            ),
            Entity(
                entity_id="v1",
                kind=EntityKind.VERSION,
                canonical_name="企业版",
            ),
            Entity(
                entity_id="v2",
                kind=EntityKind.VERSION,
                canonical_name="企业版",
            ),
        ),
        relations=(
            EntityRelation(
                relation_id="r1",
                source_id="company",
                target_id="brand1",
                relation_type=EntityRelationType.OWNS_BRAND,
            ),
            EntityRelation(
                relation_id="r2",
                source_id="company",
                target_id="brand2",
                relation_type=EntityRelationType.OWNS_BRAND,
            ),
            EntityRelation(
                relation_id="r3",
                source_id="brand1",
                target_id="p1",
                relation_type=EntityRelationType.OFFERS_PRODUCT,
            ),
            EntityRelation(
                relation_id="r4",
                source_id="brand2",
                target_id="p2",
                relation_type=EntityRelationType.OFFERS_PRODUCT,
            ),
            EntityRelation(
                relation_id="r5",
                source_id="p1",
                target_id="v1",
                relation_type=EntityRelationType.HAS_VERSION,
            ),
            EntityRelation(
                relation_id="r6",
                source_id="p2",
                target_id="v2",
                relation_type=EntityRelationType.HAS_VERSION,
            ),
        ),
    )


def _asset(
    asset_id: str,
    *,
    control: AssetControl = AssetControl.OWNED_EDITABLE,
) -> InformationAsset:
    return InformationAsset(
        asset_id=asset_id,
        title="产品页",
        kind=AssetKind.WEBPAGE,
        control=control,
        subject_entity_ids=("p1",),
        fact_ids=("f1",),
        source_url="https://example.invalid/product",
        versions=(
            AssetVersion.create(
                version_id=f"{asset_id}-v1",
                content="云帆产品支持私有化部署。",
                captured_at=NOW,
            ),
            AssetVersion.create(
                version_id=f"{asset_id}-v2",
                content="云帆产品支持私有化部署，适用于企业版。",
                captured_at=NOW,
            ),
        ),
        active_version_id=f"{asset_id}-v2",
    )


def _snapshot(*, include_assets: bool = True) -> KnowledgeSnapshot:
    assets = (
        (
            _asset("page"),
            _asset("third_party", control=AssetControl.EXTERNAL_READ_ONLY),
            _asset("owned_readonly", control=AssetControl.OWNED_READ_ONLY),
        )
        if include_assets
        else ()
    )
    facts = (
        EntityFact(
            fact=_fact("f1", value="支持私有化部署"),
            revision=1,
            recorded_at=NOW,
            evidence=FactEvidence(
                quote="云帆产品支持私有化部署。",
                locator="段落 1",
                asset_id="page" if include_assets else None,
                asset_version_id="page-v1" if include_assets else None,
            ),
        ),
        EntityFact(
            fact=_fact("f1", value="仅企业版支持私有化部署"),
            revision=2,
            recorded_at=NOW,
            supersedes_revision=1,
            evidence=FactEvidence(
                quote="云帆产品支持私有化部署，适用于企业版。",
                locator="段落 1",
                asset_id="page" if include_assets else None,
                asset_version_id="page-v2" if include_assets else None,
            ),
        ),
        EntityFact(
            fact=_fact("f_expired", effective_to=date(2025, 12, 31)),
            revision=1,
            recorded_at=NOW,
            evidence=FactEvidence(quote="已过期", locator="历史段落"),
        ),
        EntityFact(
            fact=_fact("f_internal", visibility=FactVisibility.INTERNAL),
            revision=1,
            recorded_at=NOW,
            evidence=FactEvidence(quote="内部", locator="内部段落"),
        ),
        EntityFact(
            fact=_fact(
                "f_pending", review_status=FactReviewStatus.PENDING
            ),
            revision=1,
            recorded_at=NOW,
            evidence=FactEvidence(quote="待审", locator="待审段落"),
        ),
        EntityFact(
            fact=_fact(
                "f_future",
                effective_from=date(2027, 1, 1),
                effective_to=date(2028, 12, 31),
            ),
            revision=1,
            recorded_at=NOW,
            evidence=FactEvidence(quote="未来", locator="未来段落"),
        ),
    )
    return KnowledgeSnapshot(
        snapshot_id="knowledge-v1",
        captured_at=NOW,
        catalog=_catalog(),
        facts=facts,
        assets=assets,
    )


def _task(
    *,
    snapshot: KnowledgeSnapshot,
    authorized: tuple[str, ...] = ("page",),
    actions: frozenset[EntityAction] | None = None,
) -> EntityOptimizationTask:
    return EntityOptimizationTask(
        task_id="entity-task",
        snapshot=snapshot,
        intent_clusters=(
            IntentCluster(
                cluster_id="discovery",
                intent=IntentType.DISCOVERY,
                queries=(QueryItem(query_id="q1", text="有哪些支持私有化部署的ERP？"),),
            ),
        ),
        measurement_plan=EntityMeasurementPlan(
            plan_id="plan-v1",
            version="1",
            query_version="q-v1",
            channel_refs=("offline-fixed-corpus",),
            repeats=3,
        ),
        business_objectives=("成为制造企业选型时的候选",),
        allowed_actions=actions
        or frozenset(
            {
                EntityAction.OBSERVE,
                EntityAction.EDIT_EXISTING_ASSET,
                EntityAction.CREATE_ASSET,
            }
        ),
        authorized_asset_ids=authorized,
        budget=BudgetLimits(
            max_rounds=3,
            max_tool_calls=6,
            max_model_calls=30,
            max_tokens=200_000,
        ),
        as_of=date(2026, 6, 1),
    )


class EntityContractTests(unittest.TestCase):
    def test_same_product_name_remains_two_disambiguated_entities(self):
        catalog = _catalog()
        matches = catalog.resolve_alias("云帆", kind=EntityKind.PRODUCT)
        self.assertEqual({item.entity_id for item in matches}, {"p1", "p2"})
        self.assertEqual(catalog.entity("p1").canonical_name, "云帆")
        self.assertEqual(catalog.entity("p2").canonical_name, "云帆")
        self.assertEqual(
            {item.entity_id for item in catalog.resolve_alias("云帆ERP")}, {"p1"}
        )

    def test_relations_must_reference_nodes_and_follow_kind_hierarchy(self):
        catalog = _catalog()
        with self.assertRaises(ValidationError):
            EntityCatalog(
                snapshot_id="bad-kind",
                captured_at=NOW,
                entities=catalog.entities,
                relations=(
                    EntityRelation(
                        relation_id="bad-kind",
                        source_id="company",
                        target_id="v1",
                        relation_type=EntityRelationType.HAS_VERSION,
                    ),
                ),
            )
        with self.assertRaises(ValidationError):
            EntityCatalog(
                snapshot_id="bad",
                captured_at=NOW,
                entities=catalog.entities,
                relations=(
                    EntityRelation(
                        relation_id="missing",
                        source_id="p1",
                        target_id="missing-node",
                        relation_type=EntityRelationType.HAS_VERSION,
                    ),
                ),
            )
        with self.assertRaises(ValidationError):
            EntityCatalog(
                snapshot_id="cycle",
                captured_at=NOW,
                entities=catalog.entities,
                relations=(
                    EntityRelation(
                        relation_id="a",
                        source_id="p1",
                        target_id="p2",
                        relation_type=EntityRelationType.RELATED_TO,
                    ),
                    EntityRelation(
                        relation_id="b",
                        source_id="p2",
                        target_id="p1",
                        relation_type=EntityRelationType.RELATED_TO,
                    ),
                ),
            )

    def test_history_is_retained_but_generation_uses_only_current_valid_public_facts(self):
        snapshot = _snapshot()
        self.assertEqual(len(snapshot.facts), 6)
        eligible = snapshot.approved_public_facts(as_of=date(2026, 6, 1))
        self.assertEqual([fact.fact_id for fact in eligible], ["f1"])
        self.assertEqual(eligible[0].value, "仅企业版支持私有化部署")
        task = _task(snapshot=snapshot)
        self.assertEqual(task.facts_for_generation(), eligible)
        with self.assertRaises(ValidationError):
            EntityFact(
                fact=_fact("f1"),
                revision=3,
                recorded_at=NOW,
                supersedes_revision=1,
                evidence=FactEvidence(quote="跳版", locator="段落"),
            )

    def test_incomplete_fact_history_and_bad_evidence_version_are_rejected(self):
        snapshot = _snapshot()
        with self.assertRaises(ValidationError):
            KnowledgeSnapshot(
                snapshot_id="gap",
                captured_at=NOW,
                catalog=snapshot.catalog,
                assets=snapshot.assets,
                facts=tuple(
                    item for item in snapshot.facts if item.revision == 2
                ),
            )
        with self.assertRaises(ValidationError):
            KnowledgeSnapshot(
                snapshot_id="bad-quote",
                captured_at=NOW,
                catalog=snapshot.catalog,
                assets=snapshot.assets,
                facts=(
                    EntityFact(
                        fact=_fact("f1"),
                        revision=1,
                        recorded_at=NOW,
                        evidence=FactEvidence(
                            quote="资产版本中不存在的摘录",
                            locator="段落",
                            asset_id="page",
                            asset_version_id="page-v2",
                        ),
                    ),
                ),
            )
        with self.assertRaises(ValidationError):
            KnowledgeSnapshot(
                snapshot_id="bad-evidence",
                captured_at=NOW,
                catalog=snapshot.catalog,
                assets=snapshot.assets,
                facts=(
                    EntityFact(
                        fact=_fact("f1"),
                        revision=1,
                        recorded_at=NOW,
                        evidence=FactEvidence(
                            quote="支持",
                            locator="段落",
                            asset_id="page",
                            asset_version_id="third_party-v1",
                        ),
                    ),
                ),
            )

    def test_no_webpage_is_valid_and_requires_no_asset_permission(self):
        snapshot = _snapshot(include_assets=False)
        task = _task(
            snapshot=snapshot,
            authorized=(),
            actions=frozenset(
                {
                    EntityAction.COLLECT_EVIDENCE,
                    EntityAction.CREATE_ASSET,
                    EntityAction.OBSERVE,
                }
            ),
        )
        self.assertEqual(task.authorized_asset_ids, ())
        self.assertEqual(task.snapshot.assets, ())
        self.assertEqual(
            [fact.fact_id for fact in task.facts_for_generation()], ["f1"]
        )

    def test_explicit_permission_blocks_readonly_third_party_and_ungranted_asset(self):
        snapshot = _snapshot()
        task = _task(snapshot=snapshot)
        self.assertEqual(require_editable_asset(task, "page").asset_id, "page")
        with self.assertRaises(ValidationError):
            _task(snapshot=snapshot, authorized=("third_party",))
        with self.assertRaises(ValidationError):
            _task(snapshot=snapshot, authorized=("owned_readonly",))
        with self.assertRaises(ValidationError):
            _task(snapshot=snapshot, authorized=("not-in-snapshot",))
        with self.assertRaises(AssetModificationDenied):
            require_editable_asset(task, "third_party")
        with self.assertRaises(AssetModificationDenied):
            require_editable_asset(task, "owned_readonly")
        restricted = task.model_copy(update={"authorized_asset_ids": ()})
        with self.assertRaises(AssetModificationDenied):
            require_editable_asset(restricted, "page")


if __name__ == "__main__":
    unittest.main()
