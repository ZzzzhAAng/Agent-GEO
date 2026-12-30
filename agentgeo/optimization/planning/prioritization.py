"""事实风险、业务优先级和证据强度优先于估算成本。"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Mapping

from agentgeo.knowledge import EntityOptimizationTask
from agentgeo.measurement import EntityGap, GapCategory
from agentgeo.optimization.planning.contracts import PlanActionType, PlanRisk


def is_critical(gap: EntityGap) -> bool:
    return gap.category in {
        GapCategory.FACT_ERROR,
        GapCategory.SOURCE_CONFLICT,
    }


def action_risk(
    action_type: PlanActionType, gap: EntityGap
) -> tuple[PlanRisk, str]:
    if action_type == PlanActionType.OBSERVE:
        return PlanRisk.LOW, "不改稿，仅等待权限或来源状态变化并保留证据。"
    if action_type == PlanActionType.COLLECT_EVIDENCE:
        return PlanRisk.LOW, "只发起证据核对，不直接改变回答模型见到的公开语料。"
    if action_type == PlanActionType.EXTERNAL_CORRECTION:
        return PlanRisk.MEDIUM, "涉及外部来源和沟通工单，不自动改动第三方内容。"
    if action_type == PlanActionType.CREATE_ASSET:
        return PlanRisk.MEDIUM, "新建内容若未核验可能扩大公开主张或与旧页面重复。"
    if gap.category == GapCategory.SOURCE_CONFLICT:
        return PlanRisk.HIGH, "来源之间已经矛盾，直接修改可能固化错误版本或遗漏限定条件。"
    return PlanRisk.MEDIUM, "现有资产修改可能改变事实表述、版本限定或引用支持。"


def _group_sort_key(
    estimates,
    item: dict,
    query_priorities: Mapping[str, float],
    task: EntityOptimizationTask,
) -> tuple:
    gaps = item["gaps"]
    critical = any(is_critical(gap) for gap in gaps)
    business_priority = max(
        float(query_priorities.get(gap.query_id, 1.0))
        for gap in gaps
    )
    evidence_strength = max(gap.confidence for gap in gaps)
    affected_queries = len({gap.query_id for gap in gaps})
    estimate = item.get("estimate", estimates[item["action_type"]])
    if estimate.max_cost_cny is not None:
        cost_key: tuple[int, Decimal, int] = (
            0,
            estimate.max_cost_cny,
            estimate.max_tokens,
        )
    else:
        cost_key = (
            1,
            Decimal(estimate.max_tokens),
            estimate.max_model_calls * 1000,
        )
    return (
        0 if critical else 1,
        -business_priority,
        -evidence_strength,
        -affected_queries,
        cost_key,
        0 if (item["target_asset_id"] in task.authorized_asset_ids
              and task.snapshot.asset(item["target_asset_id"]).kind == "webpage") else 1,
        item["action_type"].value,
        item["target_asset_id"] or "",
        item["target_location"] or "",
        item["fact_ids"],
    )


def rank_groups(task, groups, estimates, query_priorities, action_order):
    task_query_ids = {
        query.query_id
        for cluster in task.intent_clusters
        for query in cluster.queries
    }
    for query_id, priority in query_priorities.items():
        if query_id not in task_query_ids:
            raise ValueError(f"业务优先级包含计划外问题：{query_id}")
        if not math.isfinite(float(priority)) or priority < 0:
            raise ValueError("业务优先级必须为非负有限数值")
    order = {}
    if action_order is not None:
        if (len(action_order) != len(groups)
                or set(action_order) != {item["action_id"] for item in groups}):
            raise ValueError("排序必须为全部合格行动的排列")
        order = {key: i for i, key in enumerate(action_order)}

    def rank(item):
        key = _group_sort_key(estimates, item, query_priorities, task)
        # 不允许排序建议越过关键事实风险和冻结的业务优先级。
        return (*key[:2], order.get(item["action_id"], 0), *key[2:])

    return sorted(groups, key=rank)
