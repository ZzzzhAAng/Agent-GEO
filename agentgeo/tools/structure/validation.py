"""语义结构调整只能改变排版，不允许增删原文、改链接或改写已有组件。"""
import re

from bs4 import BeautifulSoup


def _protected(page):
    for node in list(page.find_all(True)):
        if node.name in {"p", "strong", "em", "b", "i", "h2", "h3", "h4", "h5", "h6",
                         "ul", "ol", "li", "section"} and not node.attrs:
            node.unwrap()
    page.smooth()
    return re.sub(r">\s+<", "><", str(page).strip())


def validate_structure(before: str, after: str) -> None:
    old, new = (BeautifulSoup(s, "html.parser") for s in (before, after))
    if not new.get_text(strip=True):
        raise ValueError("语义结构缺少正文")
    for group in new.find_all(["ul", "ol"]):
        if not group.find("li", recursive=False) or any(
            getattr(c, "name", None) != "li" and str(c).strip() for c in group.children
        ):
            raise ValueError("有序和无序列表需按项组织")
    if any(not li.parent or li.parent.name not in {"ol", "ul"} for li in new.find_all("li")):
        raise ValueError("列表项缺少所属列表")
    headings = new.find_all(re.compile(r"^h[1-6]$"))
    if any(not h.get_text(strip=True) for h in headings) or any(
        int(right.name[1]) > int(left.name[1]) + 1 for left, right in zip(headings, headings[1:])
    ):
        raise ValueError("标题为空或跨越层级")
    if _protected(old) != _protected(new):
        raise ValueError("结构工具改变了原文、链接或受保护的 HTML")
