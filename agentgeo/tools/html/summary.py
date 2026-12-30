"""单一可见正文摘要。既有正文不由生成模型返回。"""
from bs4 import BeautifulSoup

from agentgeo.core.html_visibility import is_visible


def update_summary(content: str, fragment: str) -> str:
    summary = BeautifulSoup(fragment, "html.parser")
    if not summary.get_text(strip=True):
        raise ValueError("摘要缺少可见正文")
    for tag in summary.find_all(True):
        if tag.name not in {"p", "strong", "b", "em", "span", "div", "br", "ul", "li"}:
            raise ValueError("摘要只能包含正文和基础排版标签")
        tag.attrs.clear()

    page = BeautifulSoup(content, "html.parser")
    container = page.article or page.main or page.body
    if container is None:
        if page.html:
            container = page.new_tag("body")
            page.html.append(container)
        else:
            container = page
    if not is_visible(container):
        raise ValueError("摘要目标位于不可见正文")
    old = page.select("div.geo-summary-box")
    if any(not is_visible(box) or box.find(["a", "article", "main", "form", "img"]) for box in old):
        raise ValueError("原摘要包含链接或独立内容，请人工复核")
    box = page.new_tag("div", attrs={"class": "geo-summary-box"})
    for child in list(summary.contents):
        box.append(child)
    title = container.find("h1", recursive=False)
    leading = title.find_next_sibling() if title else container.find(recursive=False)
    if len(old) == 1 and old[0] is leading and old[0].get_text(strip=True) == box.get_text(strip=True):
        return content
    for previous in old:
        previous.extract()
    if title:
        title.insert_after(box)
    else:
        container.insert(0, box)
    return str(page)
