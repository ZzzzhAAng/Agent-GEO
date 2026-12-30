"""兼容旧导入。实现见下列模块。"""
from .evidence.fact_binding import (
    FactMatch,
    contains_term,
    missing_qualifiers,
    bind_fact,
    validate_product_evidence,
)

__all__ = [
    "FactMatch",
    "contains_term",
    "missing_qualifiers",
    "bind_fact",
    "validate_product_evidence",
]
