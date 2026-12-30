from __future__ import annotations

import unittest
from datetime import date

from pydantic import ValidationError

from agentgeo.knowledge import (
    AssetModificationDenied,
    EntityAction,
    EntityCatalog,
    EntityFact,
    EntityKind,
    EntityRelation,
    EntityRelationType,
    FactEvidence,
    KnowledgeSnapshot,
    require_editable_asset,
)

from tests.fixtures.entities import NOW, _catalog, _fact, _snapshot, _task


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
