"""在正文维护一份有事实 ID 的产品参数表，普通表格不作为改写目标。"""
from __future__ import annotations

from collections.abc import Sequence

from bs4 import BeautifulSoup

from agentgeo.core import Fact
from agentgeo.core.html_visibility import is_visible
from agentgeo.core.protocols import FACT_TABLE_HEADERS, FACT_TABLE_VERSION


def update_fact_table(content: str, rows: Sequence[tuple[str, Fact]]) -> str:
    if not rows or len({fact.fact_id for _, fact in rows}) != len(rows):
        raise ValueError("参数表需要非空且唯一的事实 ID")
    page = BeautifulSoup(content, "html.parser")
    tables = page.find_all("table", attrs={"data-agentgeo": FACT_TABLE_VERSION})
    if len(tables) > 1:
        raise ValueError("参数表无法唯一定位")
    if tables:
        table, = tables
        if (not table.thead or not table.tbody or table.find(["a", "img", "table"])
                or tuple(c.get_text() for c in table.thead.find_all("th")) != FACT_TABLE_HEADERS):
            raise ValueError("原有参数表结构已变更，需人工复核")
    else:
        table = page.new_tag("table", attrs={"data-agentgeo": FACT_TABLE_VERSION})
        header = page.new_tag("tr")
        for label in FACT_TABLE_HEADERS:
            cell = page.new_tag("th")
            cell.string = label
            header.append(cell)
        table.append(page.new_tag("thead"))
        table.thead.append(header)
        table.append(page.new_tag("tbody"))
        container = page.article or page.main or page.body
        if container is None and page.html:
            container = page.new_tag("body")
            page.html.append(container)
        (container or page).append(table)

    if not is_visible(table):
        raise ValueError("事实表需要位于可见正文中")
    existing = {}
    for row in table.tbody.find_all("tr"):
        key = row.get("data-fact-id")
        if not key or key in existing:
            raise ValueError("参数表的原有行缺少唯一事实 ID")
        existing[key] = row

    changed = False
    for subject, fact in sorted(rows, key=lambda item: item[1].fact_id):
        if not subject.strip() or fact.review_status != "approved" or fact.visibility != "public":
            raise ValueError("每行需要明确主体和批准公开的事实")
        row = page.new_tag("tr", attrs={"data-fact-id": fact.fact_id})
        for value in (subject, fact.applies_to_version or "", fact.attribute,
                      fact.display_value, "、".join(fact.conditions)):
            cell = page.new_tag("td")
            cell.string = value
            row.append(cell)
        previous = existing.get(fact.fact_id)
        if previous is None:
            table.tbody.append(row)
        elif str(previous) != str(row):
            previous.replace_with(row)
        else:
            continue
        changed = True
    return str(page) if changed else content
