"""数量与属性口径的小型确定性工具，供事实冲突/事实准确性规则复用。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from agentgeo.core.protocols import FACT_UNITS


DECIMAL_PATTERN = r"[+-]?\d+(?:\.\d+)?"


def numeric_value(value: str, unit: str | None = None) -> tuple[Decimal, str] | None:
    """精确解析单个批准值。合写与独立单位等价，不推断自由文本中的数量或换算单位。"""
    match = re.fullmatch(rf"({DECIMAL_PATTERN})\s*(.*)", value.strip())
    if not match:
        return None
    suffix = match[2]
    if suffix and suffix != unit and suffix not in FACT_UNITS:
        return None
    if suffix and unit and suffix != unit:
        raise ValueError("事实数值中包含的单位与独立单位字段冲突")
    return Decimal(match[1]), suffix or unit or ""


_MULTIPLIERS = {
    "k": 1_000.0,
    "m": 1_000_000.0,
    "b": 1_000_000_000.0,
    "千": 1_000.0,
    "万": 10_000.0,
    "亿": 100_000_000.0,
}
# 不把型号或编码中的数字单独提取为数量。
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
    """仅消除书写差异。共享关键词的属性可能有不同单位、对象或统计口径。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", attribute)).casefold()


def extract_years(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_YEAR_RE.findall(text)))


def quantities_close(left: float, right: float, *, rel_tol: float = 0.01) -> bool:
    if left == right:
        return True
    return abs(left - right) <= rel_tol * max(abs(left), abs(right), 1.0)
