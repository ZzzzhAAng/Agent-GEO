"""按每个补丁的基版独立核对证据文字、地址、来源版本和无关正文。"""
from __future__ import annotations

from collections import Counter

from bs4 import BeautifulSoup, NavigableString

from agentgeo.core.html_visibility import is_visible
from agentgeo.core.protocols import EVIDENCE_LINK_VERSION
from agentgeo.measurement.evidence.public_links import has_bound_link, public_source

from .contracts import finding


def _notes(content):
    page = BeautifulSoup(content, "html.parser")
    notes = Counter()
    for note in page.find_all(attrs={"data-agentgeo": EVIDENCE_LINK_VERSION}):
        if (note.name != "p" or len(note.attrs) != 1 or len(note.contents) != 2
                or type(note.contents[0]) is not NavigableString or not note.a
                or note.a is not note.contents[1] or list(note.a.attrs) != ["href"]
                or note.a.find() or note.a.get_text() != "查看依据"
                or not is_visible(note)):
            raise ValueError("公开依据的结构或可见性异常")
        notes[(str(note.contents[0]), note.a["href"])] += 1
        note.extract()
    return notes, str(page)


def check_evidence_links(task, candidate, patch, before, content, eligible):
    linking = patch.generator_version == EVIDENCE_LINK_VERSION
    if not linking and EVIDENCE_LINK_VERSION not in before and EVIDENCE_LINK_VERSION not in content:
        return []
    key = patch.asset_id
    try:
        original, body = _notes(before)
        actual, updated = _notes(content)
        expected = original.copy()
        if linking:
            for fid in patch.fact_ids:
                fact = eligible.get(fid)
                source = public_source(task, fact, key) if fact and before else None
                if not source or candidate.asset(source.asset_id) != source:
                    raise ValueError("公开证据缺失、已变更或不再有效")
                if has_bound_link(task, task.snapshot.asset(key), fact):
                    continue
                subject = task.snapshot.entity(fact.entity_id).canonical_name
                expected[(subject + fact.statement() + "。", source.source_url)] = 1
            if body != updated:
                raise ValueError("添加公开依据时改动了无关正文")
        if actual != expected:
            raise ValueError("证据文字、链接或数量与原文和批准版本不一致")
    except (ValueError, KeyError) as exc:
        return [finding("invalid_evidence_link", str(exc), asset_id=key)]
    return []
