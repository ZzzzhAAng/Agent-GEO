"""实体目录、事实、知识快照与冻结任务。"""
from __future__ import annotations

from datetime import date, datetime, timezone

from agentgeo import knowledge
from agentgeo.core import BudgetLimits, Fact, FactReviewStatus, FactVisibility, QueryItem
from agentgeo.entity_factory.contracts import EntityProfile
from agentgeo.knowledge import (
    AssetControl,
    AssetKind,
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


PAGE_TIME = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)


def make_fact(**overrides) -> Fact:
    values = {
        "fact_id": "f_deployment",
        "entity_id": "yunheng",
        "attribute": "部署方式",
        "value": "支持私有化部署",
        "source_ref": "产品说明书.md#部署",
        "review_status": FactReviewStatus.APPROVED,
        "visibility": FactVisibility.PUBLIC,
        "reviewed_by": "product-owner",
        "reviewed_at": PAGE_TIME,
    }
    values.update(overrides)
    return Fact(**values)


def change(model, **fields):
    return type(model).model_validate({**model.model_dump(round_trip=True), **fields})


def profile():
    return EntityProfile(
        profile_version="v1", entity_id="a", entity_name="甲产品", aliases=("甲软件",),
        company="甲公司", website="https://a.invalid",
        facts=[dict(fact_id="f", attribute="部署方式", value="支持私有化部署",
                    source_ids=["src"], review_status="approved")],
        competitors=[dict(name="乙产品")],
        sources=[dict(source_id="src", url="https://a.invalid/intro")],
        as_of=NOW.date(),
    )


def build_entity_task(*, competitor=False, unit=False):
    entities = [knowledge.Entity(entity_id=key, kind="product", canonical_name=name)
                for key, name in [("a", "甲产品"), ("b", "乙产品")]]
    catalog = knowledge.EntityCatalog(snapshot_id="catalog", captured_at=NOW, entities=entities)
    fact = make_fact(entity_id="a", fact_id="f", attribute="服务期限" if unit else "部署方式",
                     value="30" if unit else "支持私有化部署", unit="天" if unit else None)
    record = knowledge.EntityFact(fact=fact, revision=1, recorded_at=NOW,
                evidence=knowledge.FactEvidence(quote="私有化部署" if not unit else "30天", locator="白皮书"))
    assets = []
    for key, title, html, subject, control in [
        ("product", "甲产品", "<p>甲产品是ERP系统，提供制造业功能。</p>", "a", "owned_editable"),
        ("other-page", "乙产品", "<p>乙产品不支持私有化部署。</p>", "b", "external_read_only"),
    ][:2 if competitor else 1]:
        version = knowledge.AssetVersion.create(version_id=key+"-v1", content=html,
                        captured_at=NOW, published_at=NOW.date())
        assets.append(knowledge.InformationAsset(asset_id=key, title=title, kind="webpage",
            control=control, subject_entity_ids=[subject], active_version_id=version.version_id,
            versions=[version]))
    snapshot = knowledge.KnowledgeSnapshot(snapshot_id="s", captured_at=NOW, catalog=catalog,
                                            facts=[record], assets=assets)
    return _task(snapshot=snapshot, authorized=("product",), actions=frozenset({
        knowledge.EntityAction.EDIT_EXISTING_ASSET, knowledge.EntityAction.EXTERNAL_CORRECTION}))


def conflict_task(control, prefix=""):
    task = build_entity_task()
    version = knowledge.AssetVersion.create(
        version_id="old", content=f"<p>{prefix}甲产品不支持私有化部署。</p>", captured_at=NOW,
        published_at=NOW.date(),
    )
    asset = knowledge.InformationAsset(
        asset_id="manual", title="手册", kind="product_manual", control=control,
        subject_entity_ids=["a"], active_version_id="old", versions=[version],
    )
    return task.model_copy(update={
        "snapshot": task.snapshot.model_copy(update={"assets": (*task.snapshot.assets, asset)}),
        "authorized_asset_ids": ("product", "manual") if control == "owned_editable" else ("product",),
    })


def with_scope(task, **kwargs):
    fact = task.snapshot.facts[0]
    updated = change(fact, fact=change(fact.fact, **kwargs))
    return change(task, snapshot=change(task.snapshot, facts=(updated,)))


EDITION = dict(entity_id="ed", kind="version", canonical_name="甲产品企业版", aliases=[dict(text="企业版")])
