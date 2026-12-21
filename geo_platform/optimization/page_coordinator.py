"""页面级多题优化协调：聚合指标、整页晋升和回滚。"""
from __future__ import annotations

from typing import Protocol

from geo_platform.agents.contracts import OptimizationResult
from geo_platform.core import ContentVersion, OptimizationTask

from .coordinator import RoundExecutor
from .page_contracts import (
    PageMetricSnapshot,
    PageOptimizationResult,
    PageRoundDecision,
)


class PageAssessor(Protocol):
    async def assess(
        self,
        *,
        task: OptimizationTask,
        version: ContentVersion,
        label: str,
    ) -> PageMetricSnapshot: ...


class PageOptimizationCoordinator:
    """单页多题优化。

    每轮针对一个尚未解决的优化问题生成候选，但整页是否晋升由所有优化题的
    引用率和有效样本率共同决定。
    """

    def __init__(
        self,
        round_executor: RoundExecutor,
        page_assessor: PageAssessor,
        *,
        min_valid_rate: float = 0.95,
        key_question_citation_threshold: float = 2 / 3,
    ):
        if not 0 < min_valid_rate <= 1:
            raise ValueError("min_valid_rate 必须在 (0, 1]")
        if not 0 <= key_question_citation_threshold <= 1:
            raise ValueError("key_question_citation_threshold 必须在 [0, 1]")
        self._round_executor = round_executor
        self._page_assessor = page_assessor
        self._min_valid_rate = min_valid_rate
        self._key_threshold = key_question_citation_threshold

    @staticmethod
    def _sufficient(metrics: PageMetricSnapshot, threshold: float) -> bool:
        return (
            metrics.valid_sample_rate is not None
            and metrics.valid_sample_rate >= threshold
            and metrics.citation_rate is not None
        )

    @staticmethod
    def _all_cited(metrics: PageMetricSnapshot, query_ids: list[str]) -> bool:
        return bool(query_ids) and all(
            (metrics.per_query_citation.get(query_id) or 0.0) >= 1.0
            for query_id in query_ids
        )

    def _choose_query(
        self,
        task: OptimizationTask,
        metrics: PageMetricSnapshot,
        attempted: set[str],
    ) -> str | None:
        candidates = [
            (index, query)
            for index, query in enumerate(task.queries)
            if query.query_id not in attempted
            and (metrics.per_query_citation.get(query.query_id) or 0.0) < 1.0
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (
                metrics.per_query_citation.get(item[1].query_id) or 0.0,
                metrics.per_query_mention.get(item[1].query_id) or 0.0,
                item[0],
            )
        )
        return candidates[0][1].query_id

    def _compare(
        self,
        before: PageMetricSnapshot,
        after: PageMetricSnapshot,
        baseline: PageMetricSnapshot | None = None,
    ) -> tuple[bool, str]:
        original = baseline or before
        if not self._sufficient(after, self._min_valid_rate):
            return False, "candidate_valid_rate_low"
        key_questions = [
            query_id
            for query_id, citation_rate in original.per_query_citation.items()
            if citation_rate is not None and citation_rate >= self._key_threshold
        ]
        paired = None
        if (
            before.per_query_repeat_citation
            and after.per_query_repeat_citation
        ):
            paired = self._paired_means(before, after)
            for query_id in key_questions:
                cell = paired["queries"].get(query_id)
                if cell is None:
                    return False, "insufficient_paired_evidence:" + query_id
                if cell["after"] < cell["before"]:
                    return (
                        False,
                        "key_question_regression:" + query_id,
                    )
            if not paired["queries"]:
                return False, "insufficient_paired_evidence"
            if paired["after_mean"] > paired["before_mean"]:
                return True, "paired_citation_rate_improved"
            if paired["after_mean"] < paired["before_mean"]:
                return False, "metric_regression"
            return False, "no_improvement"
        regressed = [
            query_id
            for query_id in key_questions
            if (after.per_query_citation.get(query_id) or 0.0)
            < (before.per_query_citation.get(query_id) or 0.0)
        ]
        if regressed:
            return False, "key_question_regression:" + ",".join(regressed)
        before_rate = before.citation_rate or 0.0
        after_rate = after.citation_rate or 0.0
        if after_rate > before_rate:
            return True, "citation_rate_improved"
        if after_rate < before_rate:
            return False, "metric_regression"
        return False, "no_improvement"

    @staticmethod
    def _paired_means(
        before: PageMetricSnapshot,
        after: PageMetricSnapshot,
    ) -> dict:
        """只使用双方均有效且来源顺序一致的重复，再做题等权汇总。"""
        query_differences: list[float] = []
        before_means: list[float] = []
        after_means: list[float] = []
        queries: dict[str, dict] = {}
        for query_id, before_values in before.per_query_repeat_citation.items():
            after_values = after.per_query_repeat_citation.get(query_id)
            if after_values is None:
                continue
            before_orders = before.per_query_repeat_source_order[query_id]
            after_orders = after.per_query_repeat_source_order.get(query_id, ())
            pairs: list[tuple[float, float]] = []
            for index, left_value in enumerate(before_values):
                if index >= len(after_values) or left_value is None:
                    continue
                right_value = after_values[index]
                if right_value is None:
                    continue
                if (
                    index >= len(before_orders)
                    or index >= len(after_orders)
                    or before_orders[index] != after_orders[index]
                ):
                    continue
                pairs.append((float(left_value), float(right_value)))
            if not pairs:
                continue
            left = sum(item[0] for item in pairs) / len(pairs)
            right = sum(item[1] for item in pairs) / len(pairs)
            queries[query_id] = {
                "before": left,
                "after": right,
                "paired_repeats": len(pairs),
            }
            before_means.append(left)
            after_means.append(right)
            query_differences.append(left - right)
        return {
            "queries": queries,
            "before_mean": (
                sum(before_means) / len(before_means) if before_means else 0.0
            ),
            "after_mean": (
                sum(after_means) / len(after_means) if after_means else 0.0
            ),
            "difference": (
                sum(query_differences) / len(query_differences)
                if query_differences
                else 0.0
            ),
        }

    @staticmethod
    def _decision(
        *,
        round_index: int,
        query_id: str,
        task: OptimizationTask,
        result: OptimizationResult,
        before: PageMetricSnapshot,
        after: PageMetricSnapshot | None,
        decision: str,
        reason: str,
    ) -> PageRoundDecision:
        return PageRoundDecision(
            round_index=round_index,
            chosen_query_id=query_id,
            start_version_id=task.original_version.version_id,
            round_status=result.status,
            candidate_version_id=(
                result.candidate_version.version_id
                if result.candidate_version is not None
                else None
            ),
            verification_status=(
                result.verification.status if result.verification is not None else None
            ),
            before=before,
            after=after,
            decision=decision,
            reason=reason,
        )

    async def run(self, task: OptimizationTask) -> PageOptimizationResult:
        query_ids = [query.query_id for query in task.queries]
        try:
            baseline = await self._page_assessor.assess(
                task=task,
                version=task.original_version,
                label="baseline",
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            failure = PageMetricSnapshot(
                label="baseline",
                planned_samples=0,
                valid_samples=0,
                citation_rate=None,
                mention_rate=None,
                valid_sample_rate=None,
            )
            return PageOptimizationResult(
                task_id=task.task_id,
                status="measurement_failed",
                stop_reason="baseline_assessment_error",
                original_version=task.original_version,
                selected_version=task.original_version,
                baseline_metrics=failure,
                selected_metrics=failure,
                errors=(error,),
            )
        if not self._sufficient(baseline, self._min_valid_rate):
            return PageOptimizationResult(
                task_id=task.task_id,
                status="measurement_failed",
                stop_reason="baseline_valid_rate_low",
                original_version=task.original_version,
                selected_version=task.original_version,
                baseline_metrics=baseline,
                selected_metrics=baseline,
            )
        if self._all_cited(baseline, query_ids):
            return PageOptimizationResult(
                task_id=task.task_id,
                status="no_change",
                stop_reason="baseline_all_optimization_queries_cited",
                original_version=task.original_version,
                selected_version=task.original_version,
                baseline_metrics=baseline,
                selected_metrics=baseline,
            )

        best_version = task.original_version
        best_metrics = baseline
        rounds: list[OptimizationResult] = []
        decisions: list[PageRoundDecision] = []
        errors: list[str] = []
        attempted: set[str] = set()
        no_improvement_streak = 0
        stop_reason: str | None = None

        for round_index in range(1, task.budget.max_rounds + 1):
            chosen = self._choose_query(task, best_metrics, attempted)
            if chosen is None:
                stop_reason = "all_unresolved_queries_attempted"
                break
            attempted.add(chosen)
            current_task = task.model_copy(
                update={"original_version": best_version}
            )
            try:
                result = await self._round_executor.execute(
                    current_task, query_id=chosen
                )
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                stop_reason = "round_executor_error"
                break
            rounds.append(result)
            errors.extend(result.errors)
            if result.status in {"measurement_failed", "agent_error"}:
                decisions.append(
                    self._decision(
                        round_index=round_index,
                        query_id=chosen,
                        task=current_task,
                        result=result,
                        before=best_metrics,
                        after=None,
                        decision="error",
                        reason=result.stop_reason,
                    )
                )
                stop_reason = result.stop_reason
                break
            if result.status != "verified_edit" or result.candidate_version is None:
                decisions.append(
                    self._decision(
                        round_index=round_index,
                        query_id=chosen,
                        task=current_task,
                        result=result,
                        before=best_metrics,
                        after=None,
                        decision="kept_best",
                        reason=result.stop_reason,
                    )
                )
                no_improvement_streak += 1
                if no_improvement_streak >= 2:
                    stop_reason = "consecutive_no_improvement"
                    break
                continue

            candidate = result.candidate_version
            try:
                after = await self._page_assessor.assess(
                    task=task,
                    version=candidate,
                    label=f"round-{round_index}",
                )
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                decisions.append(
                    self._decision(
                        round_index=round_index,
                        query_id=chosen,
                        task=current_task,
                        result=result,
                        before=best_metrics,
                        after=None,
                        decision="error",
                        reason="page_assessment_error",
                    )
                )
                stop_reason = "page_assessment_error"
                break
            promoted, reason = self._compare(
                best_metrics, after, baseline=baseline
            )
            decisions.append(
                self._decision(
                    round_index=round_index,
                    query_id=chosen,
                    task=current_task,
                    result=result,
                    before=best_metrics,
                    after=after,
                    decision="promoted" if promoted else "rolled_back",
                    reason=reason,
                )
            )
            if promoted:
                best_version = candidate
                best_metrics = after
                no_improvement_streak = 0
                if self._all_cited(best_metrics, query_ids):
                    stop_reason = "objective_met"
                    break
            else:
                no_improvement_streak += 1
                if no_improvement_streak >= 2:
                    stop_reason = "consecutive_no_improvement"
                    break
                if reason == "candidate_valid_rate_low":
                    stop_reason = "candidate_valid_rate_low"
                    break

        if stop_reason is None:
            stop_reason = "max_rounds_reached"
        if best_version.version_id != task.original_version.version_id:
            status = "verified_edit"
        elif stop_reason in {
            "baseline_valid_rate_low",
            "candidate_valid_rate_low",
            "baseline_measurement_failed",
            "candidate_measurement_failed",
            "page_assessment_error",
        }:
            status = "measurement_failed"
        elif stop_reason in {"round_executor_error"} or stop_reason.endswith("_error"):
            status = "agent_error"
        else:
            status = "no_improvement"
        return PageOptimizationResult(
            task_id=task.task_id,
            status=status,
            stop_reason=stop_reason,
            original_version=task.original_version,
            selected_version=best_version,
            baseline_metrics=baseline,
            selected_metrics=best_metrics,
            rounds=tuple(rounds),
            decisions=tuple(decisions),
            errors=tuple(errors),
        )
