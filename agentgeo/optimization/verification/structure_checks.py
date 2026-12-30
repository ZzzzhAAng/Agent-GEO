"""核对批准问答、前置范围和摘要之外的原文。"""
from __future__ import annotations

from bs4 import BeautifulSoup

from agentgeo.core.html_visibility import is_visible
from agentgeo.core.protocols import EXTRACTIVE_BLUF_VERSION, FAQ_VERSION
from agentgeo.measurement import render_asset_text
from agentgeo.measurement.evidence.excerpts import approved_excerpt
from agentgeo.measurement.evidence.fact_binding import bind_fact

from .contracts import finding


def _check_faq(task, page, facts):
    names = {f.entity_id: task.snapshot.entity(f.entity_id).canonical_name for f in facts}
    title = "、".join(names.values()) + " FAQ：" + "、".join(dict.fromkeys(f.attribute for f in facts))
    sections = page.select("article > section")
    if (len(sections) != len(facts) or not page.h1 or page.h1.get_text() != title
            or any(not is_visible(t) or t.name not in {"article", "h1", "h2", "p", "section"}
                   for t in page.find_all(True))):
        raise ValueError("FAQ 缺少批准的问题或存在额外内容")
    expected = [title]
    for section, fact in zip(sections, facts):
        question = fact.question(names[fact.entity_id])
        if (section.attrs != {"data-fact-id": fact.fact_id} or not section.h2 or not section.p
                or section.h2.get_text() != question or section.p.get_text() != fact.statement()):
            raise ValueError("FAQ 问题、批准值或适用条件与事实不一致")
        expected.extend([question, fact.statement()])
    if list(page.stripped_strings) != expected:
        raise ValueError("FAQ 出现额外声明")


def _body(page):
    for node in page.select("div.geo-summary-box"):
        if not is_visible(node):
            raise ValueError("原摘要位于不可见区域")
        node.extract()
    return str(page)


def _check_bluf(task, action, before, page, facts, version):
    boxes = page.select("div.geo-summary-box")
    container = page.article or page.main or page.body or page
    title = container.find("h1", recursive=False)
    leading = title.find_next_sibling() if title else container.find(recursive=False)
    if len(boxes) != 1 or boxes[0] is not leading or not is_visible(boxes[0]):
        raise ValueError("正文开头须有且仅有一个摘要")
    box = boxes[0]
    if (box.attrs != {"class": ["geo-summary-box"]} or any(
            tag.attrs or tag.name not in {"p", "strong", "b", "em", "span", "div", "br", "ul", "li"}
            for tag in box.find_all(True))):
        raise ValueError("摘要含无关结构")
    if _body(BeautifulSoup(before, "html.parser")) != _body(page):
        raise ValueError("摘要以外的正文发生变化")
    if action.excerpts or version == EXTRACTIVE_BLUF_VERSION:
        by_id = {f.fact_id: f for f in facts}
        expected = [approved_excerpt(task, action.target_asset_id, by_id[e.fact_id], e) + "。"
                    for e in action.excerpts]
        if (not expected or version != EXTRACTIVE_BLUF_VERSION or len(expected) != len(facts)
                or list(box.stripped_strings) != expected):
            raise ValueError("前置摘要与截断原文不符")
    text = render_asset_text(str(box))
    asset = task.snapshot.asset(action.target_asset_id)
    for fact in facts:
        matches = bind_fact(text, fact, task.snapshot.catalog, asset.subject_entity_ids)
        if not matches or any(m.status != "support" for m in matches):
            raise ValueError("摘要须独立保留批准事实的主体、原值和适用条件")


def check_structure(task, action, patch, before, content, facts):
    try:
        if patch.generator_version == FAQ_VERSION:
            _check_faq(task, BeautifulSoup(content, "html.parser"), facts)
        if action.edit_tool == "bluf_optimization" or patch.generator_version == EXTRACTIVE_BLUF_VERSION:
            _check_bluf(task, action, before, BeautifulSoup(content, "html.parser"), facts, patch.generator_version)
    except (ValueError, KeyError) as exc:
        return [finding("invalid_content_structure", str(exc), asset_id=patch.asset_id)]
    return []
