"""单页实验 Master。企业实体入口见 agentgeo.orchestration。

T05 处理单个目标版本、单个优化问题的一条优化尝试；多轮、版本晋升和回滚由 T06 扩展。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from agentgeo.agents.diagnosis import DiagnosisAgent
from agentgeo.agents.optimization import OptimizationAgent
from agentgeo.agents.verification import VerificationAgent
from agentgeo.core import (
    ContentVersion,
    MeasurementPhase,
    OptimizationTask,
    QueryItem,
    SampleStatus,
)

from .assessment import AssessmentAgent
from .contracts import AssessmentOutcome, OptimizationResult


class MasterAgent:
    def __init__(
        self,
        assessment: AssessmentAgent,
        diagnosis: DiagnosisAgent,
        optimization: OptimizationAgent,
        verification: VerificationAgent,
    ):
        self._assessment = assessment
        self._diagnosis = diagnosis
        self._optimization = optimization
        self._verification = verification

    @staticmethod
    def _select_query(task: OptimizationTask, query_id: str | None) -> QueryItem:
        if query_id is None:
            if len(task.queries) != 1:
                raise ValueError(
                    "T05 主 Agent 每次只处理一个问题；请通过 query_id 指定或构造单问题任务"
                )
            return task.queries[0]
        for query in task.queries:
            if query.query_id == query_id:
                return query
        raise ValueError(f"任务中不存在查询：{query_id}")

    @staticmethod
    def _failed_assessment(exc: Exception) -> AssessmentOutcome:
        return AssessmentOutcome(
            status=SampleStatus.ERROR,
            is_cited=False,
            error=f"{type(exc).__name__}: {exc}",
        )

    @staticmethod
    def _result(
        task: OptimizationTask,
        query: QueryItem,
        *,
        status: str,
        stop_reason: str,
        original: ContentVersion,
        selected: ContentVersion,
        before: AssessmentOutcome,
        candidate: ContentVersion | None = None,
        after: AssessmentOutcome | None = None,
        diagnosis=None,
        tool_decision=None,
        verification=None,
        key_changes=(),
        errors=(),
    ) -> OptimizationResult:
        return OptimizationResult(
            task_id=task.task_id,
            query_id=query.query_id,
            status=status,
            stop_reason=stop_reason,
            original_version=original,
            selected_version=selected,
            candidate_version=candidate,
            assessment_before=before,
            assessment_after=after,
            diagnosis=diagnosis,
            tool_decision=tool_decision,
            verification=verification,
            tool_key_changes=tuple(key_changes),
            errors=tuple(errors),
        )

    async def execute(
        self,
        task: OptimizationTask,
        query_id: str | None = None,
    ) -> OptimizationResult:
        task = task.for_execution()
        query = self._select_query(task, query_id)
        original = task.original_version
        try:
            before = await self._assessment.assess(
                query=query,
                target=original,
                competitors=task.competitors,
                phase=MeasurementPhase.BASELINE,
            )
        except Exception as exc:
            before = self._failed_assessment(exc)
        if before.status != SampleStatus.OK:
            return self._result(
                task,
                query,
                status="measurement_failed",
                stop_reason="baseline_measurement_failed",
                original=original,
                selected=original,
                before=before,
                errors=(before.error,),
            )
        if before.is_cited:
            return self._result(
                task,
                query,
                status="no_change",
                stop_reason="baseline_already_cited",
                original=original,
                selected=original,
                before=before,
            )

        try:
            diagnosis = await self._diagnosis.diagnose(
                query=query,
                target=original,
                assessment=before,
                approved_facts=task.approved_facts,
                allowed_tools=task.allowed_tools,
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            return self._result(
                task,
                query,
                status="agent_error",
                stop_reason="diagnosis_error",
                original=original,
                selected=original,
                before=before,
                errors=(error,),
            )
        if diagnosis.action == "no_change" or (
            diagnosis.action == "edit" and not diagnosis.eligible_tools(task.allowed_tools)
        ):
            return self._result(
                task,
                query,
                status="no_change",
                stop_reason="diagnosis_no_change" if diagnosis.action == "no_change" else "no_authorized_tool",
                original=original,
                selected=original,
                before=before,
                diagnosis=diagnosis,
            )
        if diagnosis.action == "needs_evidence":
            return self._result(
                task,
                query,
                status="needs_evidence",
                stop_reason="diagnosis_needs_evidence",
                original=original,
                selected=original,
                before=before,
                diagnosis=diagnosis,
            )

        attempt = None
        candidate = None
        verification = None
        try:
            attempt = await self._optimization.optimize(
                query=query,
                current_version=original,
                diagnosis=diagnosis,
                approved_facts=task.approved_facts,
                allowed_tools=task.allowed_tools,
            )
            candidate = ContentVersion.create(
                version_id=f"{original.version_id}:{uuid.uuid4().hex[:8]}",
                entity_id=task.entity_id,
                version_number=original.version_number + 1,
                parent_version_id=original.version_id,
                html=attempt.candidate_html,
                created_at=datetime.now(timezone.utc),
            )
            verification = await self._verification.verify(
                query=query,
                original=original,
                candidate_html=attempt.candidate_html,
                tool_decision=attempt.decision,
                approved_facts=task.approved_facts,
                key_changes=attempt.key_changes,
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            return self._result(
                task,
                query,
                status="agent_error",
                stop_reason=(
                    "verification_error" if attempt is not None and candidate is not None
                    else "optimization_error"
                ),
                original=original,
                selected=original,
                before=before,
                candidate=candidate,
                diagnosis=diagnosis,
                tool_decision=attempt.decision if attempt is not None else None,
                verification=verification,
                key_changes=attempt.key_changes if attempt is not None else (),
                errors=(error,),
            )

        if verification.status != "pass":
            status = (
                "verification_rejected"
                if verification.status == "reject"
                else "verification_review"
            )
            return self._result(
                task,
                query,
                status=status,
                stop_reason=f"verification_{verification.status}",
                original=original,
                selected=original,
                before=before,
                candidate=candidate,
                diagnosis=diagnosis,
                tool_decision=attempt.decision,
                verification=verification,
                key_changes=attempt.key_changes,
            )

        errors: list[str] = []
        after = None
        try:
            after = await self._assessment.assess(
                query=query,
                target=candidate,
                competitors=task.competitors,
                phase=MeasurementPhase.OPTIMIZED,
            )
            if after.status != SampleStatus.OK:
                errors.append(after.error)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        return self._result(
            task,
            query,
            status="verified_edit",
            stop_reason="single_round_verified_edit",
            original=original,
            selected=candidate,
            before=before,
            candidate=candidate,
            after=after,
            diagnosis=diagnosis,
            tool_decision=attempt.decision,
            verification=verification,
            key_changes=attempt.key_changes,
            errors=errors,
        )

    async def run_task(
        self,
        task: OptimizationTask,
        query_id: str | None = None,
    ):
        """T06：按任务预算运行多轮，维护最佳版本并在退化时回滚。"""
        from .coordinator import (
            IterativeOptimizationCoordinator,
        )

        return await IterativeOptimizationCoordinator(self).run(task, query_id)
