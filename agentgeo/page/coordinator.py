"""多轮优化协调：固定最佳版本、连续无改善停止和回滚。"""
from __future__ import annotations

from typing import Protocol

from .contracts import (
    AssessmentOutcome,
    IterativeOptimizationResult,
    OptimizationResult,
    RoundDecision,
    VersionMetrics,
)
from agentgeo.core import (
    OptimizationTask,
    QueryItem,
    SampleStatus,
)

from .version_manager import VersionManager


class RoundExecutor(Protocol):
    async def execute(
        self,
        task: OptimizationTask,
        query_id: str | None = None,
    ) -> OptimizationResult: ...


class IterativeOptimizationCoordinator:
    def __init__(self, round_executor: RoundExecutor):
        self._round_executor = round_executor

    @staticmethod
    def _select_query(task: OptimizationTask, query_id: str | None) -> QueryItem:
        if query_id is None:
            if len(task.queries) != 1:
                raise ValueError(
                    "T06 多轮协调每次处理一个问题；请通过 query_id 指定或构造单问题任务"
                )
            return task.queries[0]
        for query in task.queries:
            if query.query_id == query_id:
                return query
        raise ValueError(f"任务中不存在查询：{query_id}")

    @staticmethod
    def _stopped_decision(
        round_index: int,
        current_task: OptimizationTask,
        result: OptimizationResult,
        manager: VersionManager,
        *,
        decision: str,
        reason: str,
    ) -> RoundDecision:
        return RoundDecision(
            round_index=round_index,
            start_version_id=current_task.original_version.version_id,
            round_status=result.status,
            candidate_version_id=(
                result.candidate_version.version_id
                if result.candidate_version is not None
                else None
            ),
            verification_status=(
                result.verification.status if result.verification is not None else None
            ),
            before=manager.metrics,
            after=None,
            decision=decision,
            reason=reason,
        )

    async def run(
        self,
        task: OptimizationTask,
        query_id: str | None = None,
    ) -> IterativeOptimizationResult:
        task = task.for_execution()
        query = self._select_query(task, query_id)
        resolved_query_id = query.query_id
        max_rounds = task.budget.max_rounds
        current_task = task
        manager: VersionManager | None = None
        rounds: list[OptimizationResult] = []
        decisions: list[RoundDecision] = []
        errors: list[str] = []
        stop_reason: str | None = None
        no_improvement_streak = 0

        for round_index in range(1, max_rounds + 1):
            try:
                result = await self._round_executor.execute(
                    current_task, query_id=resolved_query_id
                )
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                stop_reason = "coordination_error"
                break
            rounds.append(result)
            errors.extend(result.errors)
            if manager is None:
                manager = VersionManager(task.original_version, result.assessment_before)

            if result.status == "measurement_failed":
                decisions.append(
                    self._stopped_decision(
                        round_index,
                        current_task,
                        result,
                        manager,
                        decision="error",
                        reason=result.stop_reason,
                    )
                )
                stop_reason = result.stop_reason
                break
            if result.status == "agent_error":
                decisions.append(
                    self._stopped_decision(
                        round_index,
                        current_task,
                        result,
                        manager,
                        decision="error",
                        reason=result.stop_reason,
                    )
                )
                stop_reason = result.stop_reason
                break
            if result.stop_reason == "baseline_already_cited":
                if (
                    round_index > 1
                    and manager.best_version.version_id
                    != task.original_version.version_id
                    and result.assessment_before.status == SampleStatus.OK
                ):
                    manager.update_best_assessment(result.assessment_before)
                    stop_reason = "objective_met"
                else:
                    stop_reason = "baseline_already_cited"
                decisions.append(
                    self._stopped_decision(
                        round_index,
                        current_task,
                        result,
                        manager,
                        decision="stopped",
                        reason=stop_reason,
                    )
                )
                break
            if result.status in {"no_change", "needs_evidence"}:
                decisions.append(
                    self._stopped_decision(
                        round_index,
                        current_task,
                        result,
                        manager,
                        decision="stopped",
                        reason=result.stop_reason,
                    )
                )
                stop_reason = result.stop_reason
                break
            if result.status == "verified_edit":
                after = result.assessment_after
                if (
                    after is None
                    or after.status != SampleStatus.OK
                    or result.candidate_version is None
                ):
                    decisions.append(
                        self._stopped_decision(
                            round_index,
                            current_task,
                            result,
                            manager,
                            decision="error",
                            reason="candidate_measurement_failed",
                        )
                    )
                    stop_reason = "candidate_measurement_failed"
                    break
                before_metrics = manager.metrics
                promoted, reason = manager.consider(result.candidate_version, after)
                decisions.append(
                    RoundDecision(
                        round_index=round_index,
                        start_version_id=current_task.original_version.version_id,
                        round_status=result.status,
                        candidate_version_id=result.candidate_version.version_id,
                        verification_status=(
                            result.verification.status
                            if result.verification is not None
                            else None
                        ),
                        before=before_metrics,
                        after=VersionMetrics.from_outcome(after),
                        decision="promoted" if promoted else "rolled_back",
                        reason="objective_met" if promoted and after.is_cited else reason,
                    )
                )
                if promoted:
                    no_improvement_streak = 0
                    if after.is_cited:
                        stop_reason = "objective_met"
                        break
                else:
                    no_improvement_streak += 1
                    if no_improvement_streak >= 2:
                        stop_reason = "consecutive_no_improvement"
                        break
            else:
                no_improvement_streak += 1
                decisions.append(
                    self._stopped_decision(
                        round_index,
                        current_task,
                        result,
                        manager,
                        decision="kept_best",
                        reason=result.stop_reason,
                    )
                )
                if no_improvement_streak >= 2:
                    stop_reason = "consecutive_no_improvement"
                    break

            if round_index < max_rounds:
                current_task = task.model_copy(
                    update={"original_version": manager.best_version}
                )

        if stop_reason is None:
            stop_reason = "max_rounds_reached"
        if manager is None:
            selected_assessment = AssessmentOutcome(
                status=SampleStatus.ERROR,
                error="协调器没有获得有效测量结果",
            )
            return IterativeOptimizationResult(
                task_id=task.task_id,
                query_id=resolved_query_id,
                status="agent_error",
                stop_reason=stop_reason,
                original_version=task.original_version,
                selected_version=task.original_version,
                selected_assessment=selected_assessment,
                rounds=tuple(rounds),
                decisions=tuple(decisions),
                errors=tuple(errors),
            )

        selected = manager.best_version
        selected_assessment = manager.best_assessment
        if selected.version_id != task.original_version.version_id:
            status = "verified_edit"
        elif stop_reason in {"baseline_already_cited", "diagnosis_no_change", "no_authorized_tool"}:
            status = "no_change"
        elif stop_reason == "diagnosis_needs_evidence":
            status = "needs_evidence"
        elif stop_reason in {
            "baseline_measurement_failed",
            "candidate_measurement_failed",
        }:
            status = "measurement_failed"
        elif stop_reason.endswith("_error"):
            status = "agent_error"
        else:
            status = "no_improvement"
        return IterativeOptimizationResult(
            task_id=task.task_id,
            query_id=resolved_query_id,
            status=status,
            stop_reason=stop_reason,
            original_version=task.original_version,
            selected_version=selected,
            selected_assessment=selected_assessment,
            rounds=tuple(rounds),
            decisions=tuple(decisions),
            errors=tuple(errors),
        )
