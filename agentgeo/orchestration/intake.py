"""将已复核的产品档案、事实依据和问集冻结为同一份运行范围。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Literal

from pydantic import Field

from agentgeo.agents import DecisionThresholds
from agentgeo.core import BudgetLimits, ContractModel, Fact, FactVisibility, QueryItem, sha256_text
from agentgeo.core.protocols import EditPolicy, EntityEditTool
from agentgeo.knowledge import (
    Entity, EntityAction, EntityCatalog, EntityFact, EntityMeasurementPlan, EntityOptimizationTask,
    EntityRelation, FactEvidence, InformationAsset, IntentCluster, KnowledgeSnapshot,
)
from agentgeo.knowledge.profile import EntityProfile
from agentgeo.measurement.evidence.fact_binding import validate_product_evidence
from agentgeo.measurement.metrics.policy import NATURAL_JUDGE_VERSION
from agentgeo.measurement.sampling import SamplingPlan
from agentgeo.projects import (
    ChannelProfile, MeasurementBudget, MetricPlan, ProjectProfile, QuerySpec, TaskPlan, VisibilityQueryPlan,
)
from agentgeo.question_bank.contracts import QuestionSetCandidate
from agentgeo.question_bank.review import require_reviewed_questions

from .scope import EntityRunScope


class FactApproval(ContractModel):
    """产品档案之外的审核凭据。公开权限和审核人须由资料提供方明确给出。"""
    source_id: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    reviewed_at: datetime
    visibility: FactVisibility
    evidence: FactEvidence
    applies_to_version: str | None = None
    conditions: tuple[str, ...] = ()
    unit: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None


class ProductIntake(ContractModel):
    project_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    captured_at: datetime
    profile: EntityProfile
    company_id: str = Field(min_length=1)
    brand: Entity | None = None
    versions: tuple[Entity, ...] = ()
    sibling_products: tuple[Entity, ...] = ()
    assets: tuple[InformationAsset, ...] = ()
    approvals: dict[str, FactApproval]
    questions: QuestionSetCandidate
    business_objectives: tuple[str, ...] = Field(min_length=1)
    target_customers: tuple[str, ...] = ()
    channel: ChannelProfile
    metrics: MetricPlan
    budget: MeasurementBudget
    entity_budget: BudgetLimits
    repeats: int = Field(ge=1, le=10)
    allowed_actions: frozenset[EntityAction] = frozenset({EntityAction.OBSERVE})
    authorized_asset_ids: tuple[str, ...] = ()
    measurement_mode: Literal["sandbox", "natural"] = "natural"
    sampling: SamplingPlan | None = None
    edit_tool: EditPolicy = "approved_fact_insertion"
    project_edit_tools: tuple[EntityEditTool, ...] | None = None
    allowed_edit_tools: tuple[EntityEditTool, ...] | None = None
    thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)
    deadline: datetime | None = None
    min_valid_rate: float = Field(default=0.95, gt=0, le=1)
    min_decidable_rate: float = Field(default=0.95, gt=0, le=1)
    min_valid_per_query: int = Field(default=1, ge=1)

    def _catalog(self) -> EntityCatalog:
        p = self.profile
        product = Entity(entity_id=p.entity_id, kind="product", canonical_name=p.entity_name,
                         aliases=[{"text": a} for a in p.aliases])
        company = Entity(entity_id=self.company_id, kind="company", canonical_name=p.company)
        entities = [company, product]
        relations = []

        def link(source, target, kind):
            relations.append(EntityRelation(relation_id=f"relation-{len(relations)+1}", relation_type=kind,
                                            source_id=source.entity_id, target_id=target.entity_id))

        if self.brand:
            if self.brand.kind != "brand":
                raise ValueError("brand 必须为品牌实体")
            entities.append(self.brand)
            link(company, self.brand, "owns_brand")
        link(self.brand or company, product, "offers_product")
        for version in self.versions:
            entities.append(version)
            link(product, version, "has_version")
        for other in self.sibling_products:
            entities.append(other)
            link(company, other, "offers_product")
        for competitor in p.competitors:
            if product.matches(competitor.name):
                raise ValueError("目标产品不能作为自身竞品")
            entities.append(Entity(entity_id="competitor-" + sha256_text(competitor.name.casefold())[:16],
                                   canonical_name=competitor.name, kind="product",
                                   aliases=[{"text": a} for a in competitor.aliases]))
        return EntityCatalog(snapshot_id="catalog-" + self.run_id, captured_at=self.captured_at,
                             entities=entities, relations=relations)

    def snapshot(self) -> KnowledgeSnapshot:
        p = self.profile
        catalog = self._catalog()
        rows = []
        sources = {s.source_id: s.url for s in p.sources}
        approved = [f for f in p.facts if f.review_status == "approved"]
        if set(self.approvals) != {f.fact_id for f in approved}:
            raise ValueError("已批准事实与审核凭据必须逐项对应")
        for item in approved:
            approval = self.approvals[item.fact_id]
            if item.visibility != approval.visibility:
                raise ValueError("审核公开范围与产品档案不一致")
            if approval.source_id not in item.source_ids:
                raise ValueError(f"{item.fact_id} 审核依据不属于该事实")
            if not approval.reviewed_at.tzinfo or approval.reviewed_at > self.captured_at:
                raise ValueError("事实审核时间须带时区且不得晚于快照")
            if approval.applies_to_version and not any(v.matches(approval.applies_to_version) for v in self.versions):
                raise ValueError("事实限定的版本未登记")
            fact = Fact(fact_id=item.fact_id, entity_id=p.entity_id, attribute=item.attribute, value=item.value,
                        review_status="approved", source_ref=sources[approval.source_id],
                        **approval.model_dump(exclude={"source_id", "evidence"}))
            rows.append(EntityFact(fact=fact, recorded_at=approval.reviewed_at, revision=1,
                                   evidence=approval.evidence))
        snapshot = KnowledgeSnapshot(snapshot_id="snapshot-" + self.run_id, captured_at=self.captured_at,
                                     catalog=catalog, assets=self.assets, facts=rows)
        validate_product_evidence(snapshot, p.entity_id)
        return snapshot

    def build(self) -> tuple[TaskPlan, EntityRunScope]:
        """生成企业 Master 的两个输入，不自动批准、联网或发布。"""
        p, qs = self.profile, self.questions
        require_reviewed_questions(qs, p)
        snapshot = self.snapshot()
        project = ProjectProfile(
            allowed_edit_tools=self.project_edit_tools,
            project_id=self.project_id, company_name=p.company,
            product=p.entity_name, product_entity_id=p.entity_id, aliases=p.aliases,
            brand=self.brand.canonical_name if self.brand else p.company, website_url=p.website,
            competitors=[e.name for e in p.competitors], target_customers=self.target_customers,
            source_refs=[s.url for s in p.sources], business_objectives=self.business_objectives,
            created_at=self.captured_at,
        )
        queries = VisibilityQueryPlan(
            plan_id="questions-" + self.run_id, version=qs.question_set_version, created_at=self.captured_at,
            queries=[QuerySpec(**q.model_dump(exclude={"notes", "metric_role"})) for q in qs.queries],
        )
        grouped = defaultdict(list)
        relevant = {}
        for q in queries.development_queries():
            grouped[q.cluster_id, q.intent.value].append(QueryItem(query_id=q.query_id, text=q.text))
            relevant[q.query_id] = q.relevant_fact_ids
        plan = TaskPlan(plan_id="plan-" + self.run_id, plan_version=p.profile_version,
                        created_at=self.captured_at, project=project, queries=queries,
                        channel=self.channel, metrics=self.metrics, budget=self.budget)
        scope = EntityRunScope(
            run_id=self.run_id, entity_id=p.entity_id, relevant_fact_ids=relevant,
            measurement_mode=self.measurement_mode, edit_tool=self.edit_tool,
            sampling=self.sampling, judge_version=NATURAL_JUDGE_VERSION if self.measurement_mode == "natural" else None,
            thresholds=self.thresholds, deadline=self.deadline,
            min_valid_rate=self.min_valid_rate, min_decidable_rate=self.min_decidable_rate,
            min_valid_per_query=self.min_valid_per_query,
            task=EntityOptimizationTask(
                task_id=self.task_id, snapshot=snapshot, as_of=p.as_of or self.captured_at.date(),
                measurement_plan=EntityMeasurementPlan(
                    plan_id=plan.plan_id, version=plan.plan_version, query_version=queries.version,
                    channel_refs=(self.channel.channel_id,), repeats=self.repeats,
                ),
                intent_clusters=[IntentCluster(cluster_id=k, intent=i, queries=items)
                                 for (k, i), items in grouped.items()],
                business_objectives=self.business_objectives, budget=self.entity_budget,
                allowed_edit_tools=self.allowed_edit_tools,
                allowed_actions=self.allowed_actions, authorized_asset_ids=self.authorized_asset_ids,
            ),
        )
        scope.validate_plan(plan)
        return plan, scope
