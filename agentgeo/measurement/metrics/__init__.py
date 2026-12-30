"""正式指标、按题统计与独立复测比较。初筛规则需显式导入。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.measurement.metrics.natural": ("NaturalMetrics",),
    "agentgeo.measurement.metrics.paired": ("paired_comparison", "question_weighted_summary"),
    "agentgeo.measurement.metrics.policy": (
        "METRICS", "NATURAL_JUDGE_VERSION", "NATURAL_METRICS", "is_entity_metric",
    ),
    "agentgeo.measurement.metrics.comparison": (
        "compare_intents", "paired_interval", "summarize_metric",
    ),
})
