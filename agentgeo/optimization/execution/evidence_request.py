"""按行动记录补证事实和所需材料。"""
from __future__ import annotations

from agentgeo.core import Fact, sha256_text
from agentgeo.optimization.execution.contracts import EvidenceRequest
from agentgeo.optimization.planning.contracts import PlanAction


def evidence_request(
    task_id: str, plan_id: str, action: PlanAction, facts: tuple[Fact, ...],
) -> EvidenceRequest:
    request_id = "request-" + sha256_text(
        f"{task_id}|{plan_id}|{action.action_id}"
    )[:16]
    statements = "；".join(fact.statement() for fact in facts)
    return EvidenceRequest(
        request_id=request_id,
        task_id=task_id,
        action_id=action.action_id,
        gap_ids=action.gap_ids,
        fact_ids=action.fact_ids,
        target_asset_id=action.target_asset_id,
        title=action.title,
        request_text=(
            "请为以下事实补充或确认可公开证据："
            + statements
            + "。当前未改变任何公开资产。"
        ),
        required_materials=(
            "对应事实的原始证据、来源版本与生效日期",
            "适用版本、适用对象和限制条件",
            "可公开范围以及修改/发布授权确认",
        ),
    )
