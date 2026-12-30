"""企业验收只使用由程序定义的实体指标。显示名、描述和模型输出不决定指标类别。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType


class MetricKind(str, Enum):
    ENTITY = "entity"
    SOURCE = "source"
    QUALITY = "quality"


@dataclass(frozen=True)
class MetricDefinition:
    kind: MetricKind
    higher_is_better: bool = True
    primary_intents: tuple[str, ...] = ()
    requires_counts: bool = False


METRICS = MappingProxyType({
    "target_mention": MetricDefinition(MetricKind.ENTITY, primary_intents=("discovery",)),
    "fact_error_rate": MetricDefinition(
        MetricKind.ENTITY, higher_is_better=False,
        primary_intents=("fact", "comparison", "discovery", "selection"), requires_counts=True,
    ),
    "supported_recommendation": MetricDefinition(MetricKind.ENTITY, primary_intents=("selection",)),
    "comparison_accuracy": MetricDefinition(MetricKind.ENTITY, primary_intents=("comparison",)),
    # 补充指标也用于历史的独立策略比较，不作为新企业任务的主指标。
    "relevant_fact_value_covered": MetricDefinition(MetricKind.ENTITY),
    "required_fact_coverage": MetricDefinition(MetricKind.ENTITY),
    "target_citation": MetricDefinition(MetricKind.SOURCE),
    "target_cited": MetricDefinition(MetricKind.SOURCE),
    "valid_sample_rate": MetricDefinition(MetricKind.QUALITY),
    "pair_coverage": MetricDefinition(MetricKind.QUALITY),
})

# 自然回答没有沙箱的独立判分器。仅开放能从冻结目录和逐句证据计算的指标。
NATURAL_METRICS = frozenset({"target_mention", "fact_error_rate"})
NATURAL_JUDGE_VERSION = "product-claims-v2"


def is_entity_metric(name: str, higher_is_better: bool | None = None) -> bool:
    definition = METRICS.get(name)
    return bool(
        definition and definition.kind == MetricKind.ENTITY
        and (higher_is_better is None or definition.higher_is_better == higher_is_better)
    )
