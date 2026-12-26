"""数量与属性口径的小型确定性工具，供事实冲突/事实准确性规则复用。"""
from __future__ import annotations

import re
from dataclasses import dataclass

_MULTIPLIERS = {
    "k": 1_000.0,
    "m": 1_000_000.0,
    "b": 1_000_000_000.0,
    "千": 1_000.0,
    "万": 10_000.0,
    "亿": 100_000_000.0,
}
# 只做启发式：不接受“2D/3D”中的 2/3 当数量（数字后紧跟 ASCII 字母不算）。
_QUANTITY_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k|m|b|千|万|亿)?\s*(\+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


@dataclass(frozen=True)
class Quantity:
    raw: str
    value: float
    lower_bound: bool = False


def extract_quantities(text: str) -> tuple[Quantity, ...]:
    """从文本中提取数字（支持 K/M/B/千/万/亿 与 '+' 下界）。"""
    quantities: list[Quantity] = []
    for match in _QUANTITY_RE.finditer(text):
        number = float(match.group(1).replace(",", ""))
        unit = (match.group(2) or "").lower()
        value = number * _MULTIPLIERS.get(unit, 1.0)
        quantities.append(
            Quantity(
                raw=match.group(0).strip(),
                value=value,
                lower_bound=bool(match.group(3)),
            )
        )
    return tuple(quantities)


def normalize_attribute(attribute: str) -> str:
    """粗粒度属性族：让 客户数/客户与用户数 与 2D 渲染/2D 合成可比较。"""
    value = re.sub(r"\s+", "", attribute).casefold()
    if any(word in value for word in ("推出", "发布", "上市", "时间", "日期")):
        return "timeline"
    if "客户" in value or "用户" in value:
        return "客户与用户数"
    if "渲染" in value or ("2d" in value and "合成" in value):
        return "日均2D渲染量"
    if "资产" in value:
        return "3D资产规模"
    if "场景" in value:
        return "3D场景规模"
    return value


def extract_years(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_YEAR_RE.findall(text)))


def quantities_close(left: float, right: float, *, rel_tol: float = 0.01) -> bool:
    if left == right:
        return True
    return abs(left - right) <= rel_tol * max(abs(left), abs(right), 1.0)
