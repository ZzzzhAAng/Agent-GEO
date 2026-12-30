"""同题共同样本、按语义簇汇总和配对区间。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from random import Random
from statistics import fmean
from typing import Sequence

from agentgeo.knowledge import EntityOptimizationTask
from agentgeo.measurement.retest.contracts import (
    RetestConfig,
    RetestIntentComparison,
    RetestMetricCell,
    RetestObservation,
    RetestRunResult,
    RetestUnresolved,
    aggregate_repeats,
)
from agentgeo.projects import MetricSpec, TaskPlan

from .eligibility import PairIndex


@dataclass(frozen=True)
class _Metric:
    planned: int
    paired: int
    before: float | None
    after: float | None
    deltas: tuple[float, ...]
    regressed: int

    @property
    def complete(self) -> bool:
        return self.planned == self.paired and self.planned > 0


def summarize_metric(
    spec: MetricSpec, plan: TaskPlan, run: RetestRunResult, *, repeats: int, judge_version: str | None,
) -> _Metric:
    questions = [q for q in plan.queries.hidden_validation_queries() if q.intent in spec.intent_scope]
    index = PairIndex(run.observations, model_version=plan.channel.model_id, judge_version=judge_version)
    clusters = defaultdict(list)
    paired = regressed = 0
    for query in questions:
        values = index.judgments(
            query_id=query.query_id, text=query.text, intent=query.intent.value,
            repeats=repeats, metric=spec.metric_id,
        )
        if values:
            paired += len(values)
            before, after = (float(aggregate_repeats(spec.metric_id, column)[0]) for column in zip(*values))
            clusters[query.cluster_id].append((before, after))
            regressed += int(after < before if spec.higher_is_better else after > before)
    means = [tuple(fmean(col) for col in zip(*cells)) for cells in clusters.values()]
    return _Metric(
        len(questions) * repeats, paired,
        fmean(x for x, _ in means) if means else None,
        fmean(y for _, y in means) if means else None,
        tuple((y - x) * 100 for x, y in means), regressed,
    )


def paired_interval(deltas: tuple[float, ...]):
    if len(deltas) < 2:
        return None, None
    rng = Random(0)
    samples = sorted(fmean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
    return samples[49], samples[1949]


def _mean(values: Sequence[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


def compare_intents(
    *,
    task: EntityOptimizationTask,
    config: RetestConfig,
    observations: Sequence[RetestObservation],
    unresolved: Sequence[RetestUnresolved],
) -> list[RetestIntentComparison]:
    index = PairIndex(
        observations, model_version=config.expected_model_version, judge_version=config.expected_judge_version,
    )
    comparisons: list[RetestIntentComparison] = []
    intent_order = list(
        dict.fromkeys(cluster.intent for cluster in task.intent_clusters)
    )
    for intent in intent_order:
        spec = config.intent_metrics[intent]
        queries = [
            query
            for cluster in task.intent_clusters
            if cluster.intent == intent
            for query in cluster.queries
        ]
        cells: list[RetestMetricCell] = []
        for query in queries:
            pairs = index.judgments(
                query_id=query.query_id, text=query.text, intent=intent.value,
                repeats=task.measurement_plan.repeats, metric=spec.name,
            )
            if not pairs:
                continue
            baseline_values, candidate_values = zip(*pairs)
            baseline_mean, baseline_counts = aggregate_repeats(spec.name, baseline_values)
            candidate_mean, candidate_counts = aggregate_repeats(spec.name, candidate_values)
            delta = candidate_mean - baseline_mean
            improvement = delta if spec.higher_is_better else -delta
            cells.append(
                RetestMetricCell(
                    query_id=query.query_id,
                    paired_repeats=len(baseline_values),
                    planned_repeats=task.measurement_plan.repeats,
                    baseline_counts=baseline_counts,
                    candidate_counts=candidate_counts,
                    baseline_mean=float(baseline_mean),
                    candidate_mean=float(candidate_mean),
                    delta=float(delta),
                    improvement=float(improvement),
                )
            )
        planned = len(queries) * task.measurement_plan.repeats
        common = sum(cell.paired_repeats for cell in cells)
        coverage = common / planned if planned else None
        baseline_intent = _mean(
            [Fraction(str(cell.baseline_mean)) for cell in cells]
        )
        candidate_intent = _mean(
            [Fraction(str(cell.candidate_mean)) for cell in cells]
        )
        delta_intent = _mean(
            [Fraction(str(cell.delta)) for cell in cells]
        )
        improvement_intent = _mean(
            [Fraction(str(cell.improvement)) for cell in cells]
        )
        if (
            coverage is None
            or coverage < config.min_pair_coverage
            or not cells
        ):
            decision = "insufficient_evidence"
        elif improvement_intent is not None and improvement_intent > 0:
            decision = "improved"
        elif improvement_intent is not None and improvement_intent < 0:
            decision = "regressed"
        else:
            decision = "unchanged"
        unresolved_count = sum(
            item.intent == intent for item in unresolved
        )
        comparisons.append(
            RetestIntentComparison(
                intent=intent,
                metric_name=spec.name,
                higher_is_better=spec.higher_is_better,
                planned_pairs=planned,
                common_valid_pairs=common,
                pair_coverage=coverage,
                query_cells_total=len(queries),
                compared_query_cells=len(cells),
                baseline_mean=(
                    float(baseline_intent)
                    if baseline_intent is not None
                    else None
                ),
                candidate_mean=(
                    float(candidate_intent)
                    if candidate_intent is not None
                    else None
                ),
                delta=(
                    float(delta_intent)
                    if delta_intent is not None
                    else None
                ),
                improvement=(
                    float(improvement_intent)
                    if improvement_intent is not None
                    else None
                ),
                decision=decision,
                cells=tuple(cells),
                unresolved_count=unresolved_count,
            )
        )
    return comparisons
