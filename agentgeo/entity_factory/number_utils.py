"""兼容旧导入。实现见下列模块。"""
from agentgeo.knowledge.quantities import (
    Quantity,
    extract_quantities,
    normalize_attribute,
    extract_years,
    quantities_close,
)

__all__ = [
    "Quantity",
    "extract_quantities",
    "normalize_attribute",
    "extract_years",
    "quantities_close",
]
