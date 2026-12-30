"""将可行动的已诊断缺口绑定到一个获准编辑器。执行器不做二次选择。"""
from __future__ import annotations

from decimal import Decimal

from agentgeo.core.protocols import ENTITY_EDIT_TOOLS, LOCAL_EDIT_TOOLS
from agentgeo.measurement import GapCategory, render_asset_text
from agentgeo.measurement.evidence.excerpts import approved_excerpt
from agentgeo.measurement.evidence.fact_binding import bind_fact, numeric_disagreements

from .contracts import TruncatedFact


def edit_candidates(task, gap, asset, facts, mode):
    if gap.category == GapCategory.SOURCE_CONFLICT:
        return ("fact_correction",)
    if gap.category == GapCategory.CONTEXT_TRUNCATION:
        return ("bluf_optimization",) if mode == "sandbox" else ()
    if gap.category in {GapCategory.FACT_ERROR, GapCategory.FACT_OMISSION, GapCategory.RETRIEVAL_OMISSION}:
        # 原答与批准事实相反，并不必然表示网页也写错了。
        text = render_asset_text(asset.active_version.content)
        for fact in facts:
            args = text, fact, task.snapshot.catalog, asset.subject_entity_ids
            if numeric_disagreements(*args) or any(
                m.status == "conflict" or (m.status == "uncertain" and
                    (m.negated or fact.conditions or fact.applies_to_version))
                for m in bind_fact(*args)
            ):
                return ("fact_correction",)
        if len(facts) > 1 or any(f.unit or f.conditions or f.applies_to_version
                                 or f.display_value[0].isdigit() for f in facts):
            return ("fact_table",)
        if gap.category != GapCategory.RETRIEVAL_OMISSION:
            return ("approved_fact_insertion", "entity_injection")
    # 检索未命中无法单独证明页面结构有误。结构调整仍限单页实验。
    return ()


def linking_target(task, gap, facts, policy, grants):
    """优先给已有事实的获准页面补公开依据，不能把证据页本身当成引用目标。"""
    if (policy not in ("auto", "evidence_linking") or "evidence_linking" not in grants
            or (policy == "auto" and task.allowed_edit_tools is None)
            or (task.allowed_edit_tools is not None and "evidence_linking" not in task.allowed_edit_tools)
            or gap.category not in {GapCategory.FACT_OMISSION, GapCategory.FACT_ERROR, GapCategory.RETRIEVAL_OMISSION}):
        return None
    sources = {r.evidence.asset_id for r in task.snapshot.current_fact_records() if r.fact in facts}
    options = []
    for key in task.authorized_asset_ids:
        target = task.snapshot.asset(key)
        if key in sources or any(f.entity_id not in target.subject_entity_ids for f in facts):
            continue
        text = render_asset_text(target.active_version.content)
        matches = [bind_fact(text, fact, task.snapshot.catalog, target.subject_entity_ids) for fact in facts]
        supported = all(any(m.status == "support" for m in group) and
                        not any(m.status == "conflict" for m in group) for group in matches)
        if policy == "evidence_linking" or supported:
            options.append((not supported, target.kind != "webpage", key))
    return min(options)[2] if options else None


def select_edit_tool(task, gap, asset, facts, mode, policy, grants):
    if policy is None:
        return None  # 历史独立规划器未指定编辑策略。
    if policy == "auto" and task.allowed_edit_tools is None:
        return None
    allowed = ENTITY_EDIT_TOOLS.intersection(grants)
    if task.allowed_edit_tools is not None:
        allowed = allowed.intersection(task.allowed_edit_tools)
    candidates = edit_candidates(task, gap, asset, facts, mode) if policy == "auto" else (policy,)
    return next((name for name in candidates if name in allowed), None)


def locate_truncation(task, gap, asset, facts, mode):
    if mode != "sandbox" or len(facts) != 1:
        raise ValueError("只有单项沙箱截断证据可自动提取")
    hits = [e for e in gap.evidence if e.kind == "retrieved_snippet" and e.asset_id == asset.asset_id]
    chunks = [e for e in gap.evidence if e.kind == "asset_chunk" and e.asset_id == asset.asset_id]
    if len(hits) != 1 or len(chunks) != 1:
        raise ValueError("缺少唯一的命中和截断区间")
    hit, chunk = hits[0], chunks[0]
    if (hit.ref_id != chunk.ref_id or hit.ref_id not in gap.chunk_ids or hit.rank is None
            or chunk.asset_version_id != asset.active_version_id or hit.asset_version_id != chunk.asset_version_id
            or hit.chunk_start is None or hit.visible_chars is None or chunk.start is None or chunk.end is None):
        raise ValueError("命中版本与截断区间不匹配")
    end = hit.chunk_start + hit.visible_chars
    text = render_asset_text(asset.active_version.content)
    if text[hit.chunk_start:end].strip() != hit.excerpt:
        raise ValueError("可见片段与正文不匹配")
    span = TruncatedFact(
        fact_id=facts[0].fact_id, query_id=gap.query_id, chunk_id=hit.ref_id,
        asset_version_id=asset.active_version_id, content_sha256=asset.active_version.content_sha256,
        visible_end=end, start=hit.chunk_start + chunk.start, end=hit.chunk_start + chunk.end,
    )
    approved_excerpt(task, asset.asset_id, facts[0], span)
    return span


def edit_estimate(cap, tool, *, extractive=False):
    if extractive or tool in LOCAL_EDIT_TOOLS:
        return cap.model_copy(update=dict(max_model_calls=0, max_tokens=0, max_cost_cny=Decimal("0")))
    return cap
