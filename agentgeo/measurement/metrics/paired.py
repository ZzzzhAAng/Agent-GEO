"""共同有效配对、按题等权和跨页等权统计。

缺失和无效响应不按“未引用”计分。每个逻辑槽位只取最高尝试序号；重复
恢复写入同一槽位相同内容时幂等，同一尝试出现冲突内容则拒绝统计。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Callable, Iterable, Sequence

from agentgeo.core import MeasurementSample, SampleStatus, sha256_text


MetricFunction = Callable[[MeasurementSample], float | None]


class MeasurementDataError(ValueError):
    """测量记录不能安全统计。"""


@dataclass(frozen=True)
class SampleObservation:
    page_id: str
    repeat: int
    sample: MeasurementSample

    def __post_init__(self) -> None:
        if not self.page_id:
            raise ValueError("page_id 不能为空")
        if self.repeat < 1:
            raise ValueError("重复序号必须至少为 1")

    @property
    def slot(self) -> tuple[str, str, str, int]:
        return (
            self.sample.group_id,
            self.page_id,
            self.sample.query_id,
            self.repeat,
        )


def _sample_fingerprint(sample: MeasurementSample) -> str:
    return sha256_text(sample.model_dump_json())


def canonicalize_observations(
    observations: Iterable[SampleObservation],
) -> dict[tuple[str, str, str, int], MeasurementSample]:
    """去重恢复记录，并返回 ``(group, page, query, repeat)`` 的逻辑槽位。"""
    attempts: dict[tuple[str, str, str, int], tuple[int, str, str]] = {}
    selected: dict[tuple[str, str, str, int], MeasurementSample] = {}
    for observation in observations:
        sample = observation.sample
        key = observation.slot
        attempt = sample.attempt
        fingerprint = _sample_fingerprint(sample)
        previous = attempts.get(key)
        if previous is not None:
            previous_attempt, previous_fingerprint, previous_pair_id = previous
            if sample.pair_id != previous_pair_id:
                raise MeasurementDataError(
                    "同一逻辑槽位使用了不同配对标识："
                    f"{sample.group_id}/{observation.page_id}/"
                    f"{sample.query_id}/{observation.repeat}"
                )
            if attempt == previous_attempt and fingerprint != previous_fingerprint:
                raise MeasurementDataError(
                    "同一逻辑槽位存在内容冲突："
                    f"{sample.group_id}/{observation.page_id}/"
                    f"{sample.query_id}/{observation.repeat}，尝试 {attempt}"
                )
            if attempt < previous_attempt:
                continue
        attempts[key] = (attempt, fingerprint, sample.pair_id)
        selected[key] = sample
    return selected


def _rate(value: float) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MeasurementDataError("指标值必须是 0 到 1 之间的数值")
    if not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
        raise MeasurementDataError("指标值必须是 0 到 1 之间的有限数值")
    return Fraction(str(value))


def _mean(values: Sequence[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


def _float(value: Fraction | None) -> float | None:
    return float(value) if value is not None else None


def _pp(value: Fraction | None) -> float | None:
    return float(value * 100) if value is not None else None


def _metric_value(
    sample: MeasurementSample, metric: MetricFunction
) -> tuple[Fraction | None, str | None]:
    if sample.status != SampleStatus.OK:
        return None, sample.status.value
    try:
        value = metric(sample)
    except MeasurementDataError:
        raise
    except Exception as exc:
        raise MeasurementDataError(
            f"指标计算失败：{sample.request_id}: {type(exc).__name__}: {exc}"
        ) from exc
    if value is None:
        return None, "unjudgeable"
    return _rate(value), None


def citation_metric(target_document_id: str) -> MetricFunction:
    """以目标资料是否被明确引用为 0/1 指标。"""
    if not target_document_id:
        raise ValueError("target_document_id 不能为空")

    def score(sample: MeasurementSample) -> float:
        target_labels = {
            item.label
            for item in sample.source_map
            if item.document_id == target_document_id
        }
        if not target_labels:
            raise MeasurementDataError(
                f"样本 {sample.request_id} 的来源映射不含目标 "
                f"{target_document_id}"
            )
        return 1.0 if set(sample.cited_labels) & target_labels else 0.0

    return score


def mention_metric(aliases: Sequence[str]) -> MetricFunction:
    normalized = [alias.strip().casefold() for alias in aliases if alias.strip()]
    if not normalized:
        raise ValueError("目标别名不能为空")

    def score(sample: MeasurementSample) -> float:
        answer = sample.answer.casefold()
        return 1.0 if any(alias in answer for alias in normalized) else 0.0

    return score


def _single_group_map(
    observations: Sequence[SampleObservation],
    *,
    pages: Sequence[str],
    queries: Sequence[str],
    repeats: int,
) -> dict[tuple[str, str, int], MeasurementSample]:
    """校验单组输入并改为不含组别的配对键。"""
    terminal = canonicalize_observations(observations)
    groups = {key[0] for key in terminal}
    if len(groups) > 1:
        raise MeasurementDataError(
            "单组统计只接受一个组别：" + ", ".join(sorted(groups))
        )
    allowed_pages = set(pages)
    allowed_queries = set(queries)
    mapped: dict[tuple[str, str, int], MeasurementSample] = {}
    for (_, page_id, query_id, repeat), sample in terminal.items():
        if page_id not in allowed_pages:
            raise MeasurementDataError(f"样本包含计划外页面：{page_id}")
        if query_id not in allowed_queries:
            raise MeasurementDataError(f"样本包含计划外问题：{query_id}")
        if not 1 <= repeat <= repeats:
            raise MeasurementDataError(f"样本重复序号超出计划：{repeat}")
        mapped[(page_id, query_id, repeat)] = sample
    return mapped


def question_weighted_summary(
    observations: Sequence[SampleObservation],
    *,
    pages: Sequence[str],
    queries: Sequence[str],
    repeats: int,
    metric: MetricFunction,
) -> dict:
    """单组指标：每题重复均值，再题等权，最后跨页等权。"""
    if repeats < 1:
        raise ValueError("重复次数必须至少为 1")
    if len(set(pages)) != len(pages) or len(set(queries)) != len(queries):
        raise ValueError("页面和问题列表不能包含重复项")
    terminal = _single_group_map(
        observations, pages=pages, queries=queries, repeats=repeats
    )
    planned = len(pages) * len(queries) * repeats
    if len(terminal) > planned:
        raise MeasurementDataError("终态样本数量超过计划槽位")
    cell_rows: list[dict] = []
    cell_fractions: dict[tuple[str, str], Fraction] = {}
    for page_id in pages:
        for query_id in queries:
            scores: list[Fraction] = []
            valid_repeats = 0
            for repeat in range(1, repeats + 1):
                sample = terminal.get((page_id, query_id, repeat))
                if sample is None or sample.status != SampleStatus.OK:
                    continue
                value, _ = _metric_value(sample, metric)
                if value is None:
                    continue
                scores.append(value)
                valid_repeats += 1
            mean = _mean(scores)
            if mean is None:
                continue
            cell_fractions[(page_id, query_id)] = mean
            cell_rows.append(
                {
                    "page_id": page_id,
                    "query_id": query_id,
                    "valid_repeats": valid_repeats,
                    "planned_repeats": repeats,
                    "mean": _float(mean),
                }
            )
    per_page: dict[str, dict] = {}
    page_means: list[Fraction] = []
    for page_id in pages:
        rows = [
            cell_fractions[(page_id, query_id)]
            for query_id in queries
            if (page_id, query_id) in cell_fractions
        ]
        page_mean = _mean(rows)
        if page_mean is not None:
            page_means.append(page_mean)
        per_page[page_id] = {
            "query_cells_total": len(queries),
            "compared_query_cells": len(rows),
            "mean": _float(page_mean),
        }
    overall = _mean(page_means)
    valid = sum(sample.status == SampleStatus.OK for sample in terminal.values())
    sample_scores: list[Fraction] = []
    for sample in terminal.values():
        if sample.status != SampleStatus.OK:
            continue
        value, _ = _metric_value(sample, metric)
        if value is not None:
            sample_scores.append(value)
    return {
        "planned_samples": planned,
        "terminal_samples": len(terminal),
        "valid_samples": valid,
        "sample_mean": _float(_mean(sample_scores)),
        "question_page_mean": _float(overall),
        "comparable_pages": len(page_means),
        "per_page": per_page,
        "cells": cell_rows,
    }


def paired_comparison(
    left_observations: Sequence[SampleObservation],
    right_observations: Sequence[SampleObservation],
    *,
    left_label: str,
    right_label: str,
    pages: Sequence[str],
    queries: Sequence[str],
    repeats: int,
    metric: MetricFunction,
) -> dict:
    """比较共同有效样本：页内题等权，跨页等权。

    只有双方均有效且来源顺序一致的重复才进入差值。差值定义为
    ``left - right``。缺失和无效样本单列，不视为零分。
    """
    if repeats < 1:
        raise ValueError("重复次数必须至少为 1")
    if not left_label or not right_label or left_label == right_label:
        raise ValueError("两组的标签必须非空且不同")
    if len(set(pages)) != len(pages) or len(set(queries)) != len(queries):
        raise ValueError("页面和问题列表不能包含重复项")
    left = _single_group_map(
        left_observations, pages=pages, queries=queries, repeats=repeats
    )
    right = _single_group_map(
        right_observations, pages=pages, queries=queries, repeats=repeats
    )
    cells: list[dict] = []
    cell_fractions: dict[tuple[str, str], tuple[Fraction, Fraction, Fraction]] = {}
    excluded: dict[str, int] = {}
    common_pairs = 0
    for page_id in pages:
        for query_id in queries:
            left_values: list[Fraction] = []
            right_values: list[Fraction] = []
            for repeat in range(1, repeats + 1):
                key = (page_id, query_id, repeat)
                left_sample = left.get(key)
                right_sample = right.get(key)
                if left_sample is None and right_sample is None:
                    reason = "missing_both"
                elif left_sample is None:
                    reason = "missing_left"
                elif right_sample is None:
                    reason = "missing_right"
                elif left_sample.query_version != right_sample.query_version:
                    reason = "query_version_mismatch"
                elif left_sample.model_version != right_sample.model_version:
                    reason = "model_version_mismatch"
                elif left_sample.prompt_version != right_sample.prompt_version:
                    reason = "prompt_version_mismatch"
                elif left_sample.pair_id != right_sample.pair_id:
                    reason = "pair_id_mismatch"
                elif ({s.label: s.document_id for s in left_sample.source_map}
                      != {s.label: s.document_id for s in right_sample.source_map}):
                    reason = "source_map_mismatch"
                elif left_sample.source_order != right_sample.source_order:
                    reason = "source_order_mismatch"
                else:
                    left_value, left_reason = _metric_value(left_sample, metric)
                    right_value, right_reason = _metric_value(right_sample, metric)
                    if left_value is None or right_value is None:
                        reason = "invalid_" + "_".join(
                            item
                            for item in (left_reason, right_reason)
                            if item is not None
                        )
                    else:
                        reason = None
                        common_pairs += 1
                        left_values.append(left_value)
                        right_values.append(right_value)
                if reason is not None:
                    excluded[reason] = excluded.get(reason, 0) + 1
            if not left_values:
                continue
            left_mean = _mean(left_values)
            right_mean = _mean(right_values)
            assert left_mean is not None and right_mean is not None
            difference = left_mean - right_mean
            cell_fractions[(page_id, query_id)] = (
                left_mean,
                right_mean,
                difference,
            )
            cells.append(
                {
                    "page_id": page_id,
                    "query_id": query_id,
                    "paired_valid_repeats": len(left_values),
                    "left_mean": _float(left_mean),
                    "right_mean": _float(right_mean),
                    "difference": _float(difference),
                    "difference_pp": _pp(difference),
                }
            )
    per_page: dict[str, dict] = {}
    page_left: list[Fraction] = []
    page_right: list[Fraction] = []
    page_diffs: list[Fraction] = []
    for page_id in pages:
        rows = [
            cell_fractions[(page_id, query_id)]
            for query_id in queries
            if (page_id, query_id) in cell_fractions
        ]
        left_page = _mean([item[0] for item in rows])
        right_page = _mean([item[1] for item in rows])
        diff_page = _mean([item[2] for item in rows])
        if left_page is not None and right_page is not None and diff_page is not None:
            page_left.append(left_page)
            page_right.append(right_page)
            page_diffs.append(diff_page)
        per_page[page_id] = {
            "query_cells_total": len(queries),
            "compared_query_cells": len(rows),
            "left_mean": _float(left_page),
            "right_mean": _float(right_page),
            "difference": _float(diff_page),
            "difference_pp": _pp(diff_page),
        }
    overall_left = _mean(page_left)
    overall_right = _mean(page_right)
    overall_diff = _mean(page_diffs)
    total_pairs = len(pages) * len(queries) * repeats
    total_cells = len(pages) * len(queries)
    return {
        "left_label": left_label,
        "right_label": right_label,
        "total_pairs": total_pairs,
        "common_valid_pairs": common_pairs,
        "pair_coverage": common_pairs / total_pairs if total_pairs else None,
        "query_cells_total": total_cells,
        "compared_query_cells": len(cells),
        "cell_coverage": len(cells) / total_cells if total_cells else None,
        "comparable_pages": len(page_diffs),
        "excluded_pairs": dict(sorted(excluded.items())),
        "left_mean": _float(overall_left),
        "right_mean": _float(overall_right),
        "difference": _float(overall_diff),
        "difference_pp": _pp(overall_diff),
        "per_page": per_page,
        "cells": cells,
    }
