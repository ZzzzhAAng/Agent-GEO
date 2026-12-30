"""为检索和事实绑定提取相同的可见正文及行边界。"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from agentgeo.core.html_visibility import hides_content


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _inline_text(node: Tag) -> str:
    return _clean_text(node.get_text())


def _render_node(node) -> list[str]:
    if isinstance(node, NavigableString):
        text = _clean_text(str(node))
        return [text] if text else []
    if not isinstance(node, Tag):
        return []
    name = node.name.lower()
    if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        text = _inline_text(node)
        return [f"{'#' * int(name[1])} {text}"] if text else []
    if name in {"ul", "ol"}:
        lines: list[str] = []
        for index, item in enumerate(node.find_all("li", recursive=False), start=1):
            text = _inline_text(item)
            if text:
                prefix = "- " if name == "ul" else f"{index}. "
                lines.append(prefix + text)
        return lines
    if name == "table":
        rows: list[str] = []
        headers = []
        for row_index, row in enumerate(node.find_all("tr")):
            nodes = row.find_all(["th", "td"], recursive=False)
            cells = [_inline_text(cell) for cell in nodes]
            if not cells:
                continue
            # 普通参数表按列关联属性名，避免借用另一列的数值。跨行、合并列不推断。
            if any(cell.has_attr("colspan") or cell.has_attr("rowspan") for cell in nodes):
                headers = []
            elif row_index == 0 and all(cell.name == "th" for cell in nodes) and "属性" not in cells:
                headers = cells
            elif headers and len(headers) == len(cells) and all(cell.name == "td" for cell in nodes):
                scope = {"产品", "产品名称", "名称", "型号", "版本", "适用版本", "条件", "适用条件"}
                pairs = list(zip(headers, cells))
                context = " ".join(value for key, value in pairs if key in scope and value)
                fields = [(key, value) for key, value in pairs if key and key not in scope and value]
                if fields and context:
                    rows.extend(f"{context} {key}：{value}" for key, value in fields)
                    continue
            rows.append("| " + " | ".join(cells) + " |")
            if row_index == 0 and row.find("th"):
                rows.append("| " + " | ".join("---" for _ in cells) + " |")
        return rows
    if name in {"p", "blockquote"}:
        text = _inline_text(node)
        return [text] if text else []
    if name in {"br", "hr", "img"}:
        return []
    lines: list[str] = []
    inline: list[str] = []

    def flush():
        text = _clean_text("".join(inline))
        if text:
            lines.append(text)
        inline.clear()

    for child in node.children:
        if isinstance(child, NavigableString):
            inline.append(str(child))
        elif child.name in {"span", "a", "b", "i", "em", "strong", "small", "sup", "sub", "code"}:
            inline.append(child.get_text())
        else:
            flush()
            lines.extend(_render_node(child))
    flush()
    return lines


def render_asset_text(content: str, *, element_id: str | None = None) -> str:
    """保留标题、列表和表格的可见文本。指定区域时先排除整页中的隐藏子树。"""
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup.find_all(lambda t: hides_content(t.name, t.attrs)):
        tag.extract()
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    for br in soup.find_all("br"):
        br.replace_with(" ")
    if element_id is not None:
        soup = soup.find(id=element_id)
        if soup is None:
            return ""
    lines = _render_node(soup)
    if not lines:
        plain = _clean_text(soup.get_text(" ", strip=True))
        if plain:
            lines.append(plain)
    return "\n".join(line for line in lines if line).strip()
