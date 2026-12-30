"""从受控检索的可见正文偏移恢复完整、可证实的产品断言。"""
from __future__ import annotations

import re

from .fact_binding import bind_fact
from .text import render_asset_text


def approved_excerpt(task, asset_id, fact, span) -> str:
    asset = task.snapshot.asset(asset_id)
    version = asset.active_version
    if (not asset.public_readable or fact.fact_id != span.fact_id
            or not any(q.query_id == span.query_id for c in task.intent_clusters for q in c.queries)
            or span.asset_version_id != version.version_id or version.content_sha256 != span.content_sha256
            or not span.chunk_id.startswith(f"{asset_id}@{version.version_id}#")
            or span.end <= span.visible_end):
        raise ValueError("截断依据与问题、基版或实际可见范围不匹配")
    text = render_asset_text(version.content)
    matches = [m for m in bind_fact(text, fact, task.snapshot.catalog, asset.subject_entity_ids)
               if m.status == "support" and (m.start, m.end) == (span.start, span.end)]
    if len(matches) != 1:
        raise ValueError("无法在指定区间核实同一主体及条件的原文")
    clause = matches[0].clause
    # 分句匹配不能丢掉逗号前后的“仅限”“除外”等限定。
    left = max(text.rfind(c, 0, span.start) for c in "。！？!?\n") + 1
    right = re.search(r"[。！？!?\n]", text[span.end:])
    sentence = text[left:span.end + right.start() if right else len(text)].strip()
    if sentence != clause or (right and right.group() in "?？"):
        raise ValueError("截断内容不是独立陈述句，须人工核实完整限制条件")
    name = task.snapshot.entity(fact.entity_id).canonical_name
    scope = (fact.applies_to_version or "") + "".join(fact.conditions)
    # 只前置独立的批准断言，不能把附加卖点或复合句带入摘要。
    if clause == fact.statement() and asset.subject_entity_ids == (fact.entity_id,):
        return name + clause
    if clause == name + fact.statement() or re.fullmatch(
        re.escape(name + scope) + r"\s*(?:" + re.escape(fact.attribute)
        + r"\s*(?:为期|为|是|[:：=])?\s*)?" + re.escape(fact.display_value), clause,
    ):
        return clause
    raise ValueError("截断原句含其他表述，须复核后再前置")
