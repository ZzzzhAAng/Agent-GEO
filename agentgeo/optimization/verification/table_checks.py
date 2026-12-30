"""按冻结事实独立复核表格的每行，正文其他位置的正确值不能代替本行依据。"""
from __future__ import annotations

from bs4 import BeautifulSoup, Tag

from agentgeo.core.html_visibility import is_visible
from agentgeo.core.protocols import FACT_TABLE_HEADERS, FACT_TABLE_VERSION

from .contracts import finding


def _children(node, allowed_tags):
    children = [child for child in node.children if isinstance(child, Tag) or child.strip()]
    if any(not isinstance(child, Tag) or child.name not in allowed_tags for child in children):
        raise ValueError("事实表包含无法核实的内容")
    return children


def _rows(content: str) -> tuple[dict[str, tuple[str, ...]], str]:
    page = BeautifulSoup(content, "html.parser")
    tables = page.find_all("table", attrs={"data-agentgeo": FACT_TABLE_VERSION})
    if not tables:
        return {}, str(page)
    if len(tables) != 1:
        raise ValueError("无法唯一定位事实表")
    table, = tables
    if table.find_parent("table") or not is_visible(table):
        raise ValueError("事实表需要位于可见正文中")
    sections = _children(table, {"thead", "tbody"})
    if (list(table.attrs) != ["data-agentgeo"] or [s.name for s in sections] != ["thead", "tbody"]
            or any(s.attrs for s in sections) or len(_children(table.thead, {"tr"})) != 1
            or table.thead.tr.attrs or any(c.attrs or c.find() for c in _children(table.thead.tr, {"th"}))
            or tuple(c.get_text() for c in table.thead.find_all("th")) != FACT_TABLE_HEADERS):
        raise ValueError("事实表缺少固定表头或数据区")
    rows = {}
    for row in _children(table.tbody, {"tr"}):
        key = row.get("data-fact-id")
        cells = _children(row, {"td"})
        if (not key or key in rows or len(row.attrs) != 1 or len(cells) != len(FACT_TABLE_HEADERS)
                or len(row.find_all(True)) != len(cells) or any(c.attrs for c in cells)):
            raise ValueError("事实表行标识、列数或单元格结构不合法")
        rows[key] = tuple(c.get_text() for c in cells)
    if not rows:
        raise ValueError("事实表为空")
    table.extract()
    return rows, str(page)


def check_fact_table(asset, before, patches, eligible, catalog):
    required = {fid for patch in patches if patch.generator_version == FACT_TABLE_VERSION for fid in patch.fact_ids}
    content = asset.active_version.content
    if not required and FACT_TABLE_VERSION not in before and FACT_TABLE_VERSION not in content:
        return []
    try:
        original, original_body = _rows(before)
        rows, candidate_body = _rows(content)
    except ValueError as exc:
        return [finding("invalid_fact_table", str(exc), asset_id=asset.asset_id)]
    if rows.keys() != original.keys() | required:
        return [finding("fact_table_scope_mismatch", "事实表行与原表和本次批准事实范围不一致。",
                        asset_id=asset.asset_id)]
    if required and original_body != candidate_body:
        return [finding("fact_table_body_changed", "生成事实表时改动了表外正文。", asset_id=asset.asset_id)]
    findings = []
    for key, values in rows.items():
        fact = eligible.get(key)
        if (not fact or fact.entity_id not in asset.subject_entity_ids
                or (key not in required and original[key] != values)
                or values != (catalog.entity(fact.entity_id).canonical_name, fact.applies_to_version or "",
                              fact.attribute, fact.display_value, "、".join(fact.conditions))):
            findings.append(finding("fact_table_row_mismatch", "事实表行与批准的主体、值、单位或范围不一致。",
                                    asset_id=asset.asset_id, fact_id=key))
    return findings
