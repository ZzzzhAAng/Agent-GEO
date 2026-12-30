"""正文读取、编辑和核验共用的 HTML 可见性规则。"""
from __future__ import annotations

from html.parser import HTMLParser
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bs4 import Tag


def hides_content(name: str, attrs: dict) -> bool:
    """只判断静态文档中的隐藏子树，不推断外部样式或脚本效果。"""
    return (name in {"head", "script", "style", "template", "noscript"}
            or "hidden" in attrs
            or str(attrs.get("aria-hidden", "")).strip().casefold() == "true")


def is_visible(node: Tag) -> bool:
    return not any(hides_content(tag.name, tag.attrs) for tag in (node, *node.parents))


_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


class VisibleHTMLParser(HTMLParser):
    """只向子类报告可见元素的开始和结束，偏移量始终指向未转义的原始 HTML。"""

    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self._starts = [0, *(m.end() for m in re.finditer("\n", source))]
        self._hidden: list[str] = []
        self.feed(source)
        self.close()

    def source_offset(self) -> int:
        line, column = self.getpos()
        return self._starts[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if self._hidden or hides_content(tag, dict(attrs)):
            self.on_hidden()
            # 隐藏子树中只跟踪同名嵌套，其余结束标签不会恢复可见性。
            if tag not in _VOID and (not self._hidden or tag == self._hidden[-1]):
                self._hidden.append(tag)
            return
        self.on_start(tag)

    def handle_endtag(self, tag):
        if self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
            return
        self.on_end(tag)

    def on_hidden(self):
        pass

    def on_start(self, tag):
        pass

    def on_end(self, tag):
        pass
