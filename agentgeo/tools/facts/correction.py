"""在唯一的独立事实句上替换错误文字。保留其他内容的原始 HTML 字节。"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
import re

from agentgeo.core import Fact, sha256_text
from agentgeo.core.html_visibility import VisibleHTMLParser
from agentgeo.core.protocols import FACT_UNITS


class _Paragraphs(VisibleHTMLParser):
    """记录可编辑文本节点的源位置。遇到链接、实体引用或复杂结构时放弃该段。"""

    def __init__(self, source: str):
        self.blocks: list[list[tuple[int, str]]] = []
        self.block = None
        self.parts = []
        super().__init__(source)
        if "<" not in source and "&" not in source:
            self.blocks.append([(0, source)])

    def on_hidden(self):
        self.block = None

    def on_start(self, tag):
        if tag in {"p", "li"}:
            self.block = tag
            self.parts = []
        elif tag not in {"strong", "b", "em", "i", "span", "u"}:
            self.block = None

    def on_end(self, tag):
        if tag == self.block and self.parts:
            self.blocks.append(self.parts)
            self.block = None

    def handle_data(self, data):
        if self.block is not None:
            self.parts.append((self.source_offset(), data))

    def handle_entityref(self, name):
        self.block = None

    handle_charref = handle_comment = handle_entityref


@dataclass(frozen=True)
class Correction:
    asset_id: str
    base_version_id: str
    expected_content_sha256: str
    fact_id: str
    start: int
    original_text: str
    replacement: str

    def apply(self, content: str, *, asset_id: str, version_id: str) -> str:
        end = self.start + len(self.original_text)
        if (asset_id != self.asset_id or version_id != self.base_version_id
                or sha256_text(content) != self.expected_content_sha256
                or content[self.start:end] != self.original_text):
            raise ValueError("纠错基版、正文指纹或定位原文不一致")
        return content[:self.start] + escape(self.replacement, quote=False) + content[end:]


def _correct_sentence(text: str, subject: str, fact: Fact) -> str | None:
    """只纠正明确主语下的肯否、范围和属性值，不推断其他版本或改写复合句。"""
    scope = (fact.applies_to_version or "") + "".join(fact.conditions)
    prefix = rf"(\s*{re.escape(subject)}\s*)"
    if scope:
        prefix += rf"(?:(?:所有版本|全部版本|全版本|全系列|所有客户|任意版本)(?:均|都)?|{re.escape(scope)})?"
    value = fact.display_value
    if value.startswith(("支持", "不支持")):
        capability = re.escape(value.removeprefix("不"))
        pattern = rf"(?:不|未|尚未|暂不|并不|无法)?{capability}"
        label = ""
    else:
        units = set(FACT_UNITS)
        if fact.unit:
            units.add(fact.unit)
        pattern = rf"[+-]?\d+(?:\.\d+)?(?:\s*(?:{'|'.join(map(re.escape, sorted(units)))}))?"
        if not re.fullmatch(pattern, value):
            return None
        label = rf"({re.escape(fact.attribute)}\s*(?:为期|为|是|[:：=])?\s*)"
    match = re.fullmatch(prefix + label + pattern + r"(\s*[。.]?\s*)", text)
    if not match:
        return None
    return match[1] + scope + (match[2] if label else "") + value + match[match.lastindex]


def _locate(parts, original, corrected):
    start = 0
    while start < min(len(original), len(corrected)) and original[start] == corrected[start]:
        start += 1
    old_end, new_end = len(original), len(corrected)
    while old_end > start and new_end > start and original[old_end-1] == corrected[new_end-1]:
        old_end -= 1
        new_end -= 1
    offset = 0
    for position, text in parts:
        if offset <= start and old_end <= offset + len(text):
            return position + start - offset, original[start:old_end], corrected[start:new_end]
        offset += len(text)
    raise ValueError("需同时改动多个 HTML 节点，转人工复核")


def locate_correction(
    *, asset_id: str, base_version_id: str, expected_content_sha256: str,
    content: str, subject: str, fact: Fact,
) -> Correction:
    if fact.review_status != "approved" or fact.visibility != "public":
        raise ValueError("只能使用已批准的公开事实")
    if sha256_text(content) != expected_content_sha256:
        raise ValueError("纠错基版正文指纹不一致")
    matches = []
    for parts in _Paragraphs(content).blocks:
        text = "".join(value for _, value in parts)
        corrected = _correct_sentence(text, subject, fact)
        if corrected is not None:
            matches.append((parts, text, corrected))
    if len(matches) != 1:
        raise ValueError("无法唯一定位待纠正的独立事实句，转人工复核")
    return Correction(asset_id, base_version_id, expected_content_sha256, fact.fact_id,
                      *_locate(*matches[0]))
