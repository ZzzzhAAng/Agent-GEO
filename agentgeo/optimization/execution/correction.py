"""只制作第三方纠错草稿，不联系外部来源。"""
from __future__ import annotations

from agentgeo.core import Fact, sha256_text
from agentgeo.knowledge import AssetControl, InformationAsset
from agentgeo.optimization.execution.contracts import CorrectionTicket
from agentgeo.optimization.planning.contracts import PlanAction


def correction_ticket(
    task_id: str, plan_id: str, action: PlanAction, asset: InformationAsset, facts: tuple[Fact, ...],
) -> CorrectionTicket:
    if not asset.public_readable or asset.control != AssetControl.EXTERNAL_READ_ONLY:
        raise ValueError("第三方纠错工单只能指向外部只读资产。")
    ticket_id = "ticket-" + sha256_text(
        f"{task_id}|{plan_id}|{action.action_id}"
    )[:16]
    return CorrectionTicket(
        ticket_id=ticket_id,
        task_id=task_id,
        action_id=action.action_id,
        target_asset_id=asset.asset_id,
        source_url=asset.source_url,
        gap_ids=action.gap_ids,
        fact_ids=action.fact_ids,
        title=action.title,
        issue_summary=(
            action.rationale + " " + action.risk_notes
        ),
        requested_change=(
            "请来源方核对当前版本，并按批准事实修正冲突表述；"
            "工单仅生成草稿，不自动发布或修改第三方页面。"
        ),
        fact_statements=tuple(fact.statement() for fact in facts),
    )
