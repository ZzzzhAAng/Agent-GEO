"""在正文末尾添加可独立核对的事实与公开依据，不输出内部标识或审核摘录。"""
from __future__ import annotations

from bs4 import BeautifulSoup

from agentgeo.core.html_visibility import is_visible
from agentgeo.core.protocols import EVIDENCE_LINK_VERSION


def append_links(content: str, rows: list[tuple[str, str]]) -> str:
    page = BeautifulSoup(content, "html.parser")
    container = page.article or page.main or page.body or page
    if not is_visible(container) or (container is page and page.html):
        raise ValueError("无法定位可见正文")
    if any(not is_visible(p) for p in page.find_all(attrs={"data-agentgeo": EVIDENCE_LINK_VERSION})):
        raise ValueError("原有证据链接位于不可见区域")
    changed = False
    for statement, url in rows:
        if any(p.get_text() == statement + "查看依据" and p.a and p.a.get("href") == url
               for p in container.find_all("p", attrs={"data-agentgeo": EVIDENCE_LINK_VERSION})):
            continue
        note = page.new_tag("p", attrs={"data-agentgeo": EVIDENCE_LINK_VERSION})
        note.append(statement)
        anchor = page.new_tag("a", href=url)
        anchor.string = "查看依据"
        note.append(anchor)
        container.append(note)
        changed = True
    return str(page) if changed else content
