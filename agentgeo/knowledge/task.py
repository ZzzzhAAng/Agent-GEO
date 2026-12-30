"""实体优化任务、意图簇、测量计划和授权范围。"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import BudgetLimits, ContractModel, Fact, QueryItem
from agentgeo.core.protocols import EntityEditTool

from .permissions import EntityAction
from .snapshot import KnowledgeSnapshot


class IntentType(str, Enum):
    DISCOVERY = "discovery"
    FACT = "fact"
    SELECTION = "selection"
    COMPARISON = "comparison"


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
    allowed_edit_tools: tuple[EntityEditTool, ...] | None = Field(default=None, exclude_if=lambda v: v is None)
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
            if not asset.public_readable:
                raise ValueError(f"资产 {asset_id} 不属于可公开读取的优化对象")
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
