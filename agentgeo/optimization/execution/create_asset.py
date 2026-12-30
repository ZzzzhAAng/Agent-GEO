"""按批准事实生成独立 FAQ 及初始版本。"""
from __future__ import annotations

import html
from datetime import datetime

from agentgeo.core import Fact, FactVisibility, sha256_text
from agentgeo.core.protocols import FAQ_VERSION
from agentgeo.knowledge import AssetControl, AssetKind, AssetVersion, InformationAsset
from agentgeo.optimization.execution.contracts import PatchProposal, ResourceUsage
from agentgeo.optimization.planning.contracts import PlanAction


def propose_faq(task, facts: tuple[Fact, ...], usage: ResourceUsage) -> PatchProposal:
    article_title = "、".join(
        dict.fromkeys(fact.attribute for fact in facts)
    )
    subject_names = "、".join(
        dict.fromkeys(
            task.snapshot.entity(fact.entity_id).canonical_name
            for fact in facts
        )
    )
    sections = "\n".join(
        f'<section data-fact-id="{html.escape(fact.fact_id, quote=True)}">'
        f"<h2>{html.escape(fact.question(task.snapshot.entity(fact.entity_id).canonical_name), quote=False)}</h2>"
        f"<p>{html.escape(fact.statement(), quote=False)}</p></section>"
        for fact in facts
    )
    return PatchProposal(
        content=(
            f"<article><h1>{html.escape(subject_names, quote=False)} "
            f"FAQ：{html.escape(article_title, quote=False)}</h1>\n"
            f"{sections}\n</article>"
        ),
        summary=f"按批准事实生成独立 FAQ：{article_title}",
        fact_ids=tuple(fact.fact_id for fact in facts),
        generator_version=FAQ_VERSION,
        usage=usage,
    )


def create_asset(
    task_id: str, plan_id: str, action: PlanAction, facts: tuple[Fact, ...],
    proposal: PatchProposal, timestamp: datetime,
) -> InformationAsset:
    asset_id = "faq-" + sha256_text(f"{task_id}|{plan_id}|{action.action_id}")[:12]
    version_id = f"{asset_id}-v1"
    new_version = AssetVersion.create(
        version_id=version_id,
        content=proposal.content,
        captured_at=timestamp,
        published_at=None,
    )
    subject_ids = tuple(
        dict.fromkeys(fact.entity_id for fact in facts)
    )
    article_title = "、".join(
        dict.fromkeys(fact.attribute for fact in facts)
    )
    return InformationAsset(
        asset_id=asset_id,
        title="FAQ：" + article_title,
        kind=AssetKind.FAQ,
        control=AssetControl.OWNED_EDITABLE,
        subject_entity_ids=subject_ids,
        fact_ids=proposal.fact_ids,
        source_url=None,
        visibility=FactVisibility.PUBLIC,
        versions=(new_version,),
        active_version_id=version_id,
    )
