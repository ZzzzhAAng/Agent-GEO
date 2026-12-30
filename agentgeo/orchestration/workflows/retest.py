"""复测准入、独立采样和计费。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from agentgeo.knowledge import EntityOptimizationTask
from agentgeo.llm import BudgetLedger, BudgetTracker
from agentgeo.measurement.retest.contracts import (
    RetestAdmissionError,
    RetestApproval,
    RetestRunResult,
)
from agentgeo.measurement.retest.judge import RuleBasedRetestJudge
from agentgeo.measurement.retest.runner import PairedRetestRunner
from agentgeo.optimization.execution.contracts import EntityExecutionResult
from agentgeo.optimization.verification.admission import CandidateAdmissionError, validate_candidate
from agentgeo.projects import (
    BudgetUsage,
    ProjectTaskState as State,
    ReleaseError,
    TaskDocument,
    TaskPlan,
)

from ..context import WorkflowContext, prefix
from ..scope import EntityRunScope
from .decision import decision_input


class EntityRetestRunner(PairedRetestRunner):
    """通过任务、执行批次和核验凭据校验后才能启动整组复测。"""

    @staticmethod
    def validate_admission(
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        approval: RetestApproval,
    ) -> None:
        """保留旧的独立复测入口和错误类型。"""
        try:
            validate_candidate(task=task, execution=execution, approval=approval)
        except CandidateAdmissionError as exc:
            raise RetestAdmissionError(str(exc)) from exc

    async def run(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        approval: RetestApproval,
        budget: BudgetTracker | BudgetLedger | None = None,
        run_id: str | None = None,
    ) -> RetestRunResult:
        self.validate_admission(
            task=task, execution=execution, approval=approval
        )
        candidate_snapshot = execution.candidate_snapshot
        assert candidate_snapshot is not None
        return await self._measure(
            task=task, candidate_snapshot=candidate_snapshot, approval=approval,
            changed_fact_ids=frozenset(key for patch in execution.patch_records for key in patch.fact_ids),
            budget=budget, run_id=run_id,
        )


def check_judge(scope: EntityRunScope, plan: TaskPlan, judge) -> None:
    evaluator = RuleBasedRetestJudge if judge is None else judge
    capabilities = getattr(evaluator, "supported_metrics", None)
    required = {m.metric_id for m in (plan.metrics.primary_metric, *plan.metrics.protection_metrics)}
    if capabilities is not None and (missing := required - set(capabilities)):
        raise ValueError("复测判分器缺少已冻结的验收指标：" + ", ".join(sorted(missing)))
    version = getattr(evaluator, "judge_version", None)
    if scope.judge_version and version and version != scope.judge_version:
        raise ValueError("复测判分器与冻结版本不一致")


async def remeasure(
    ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *, execution, verification,
    answerer, judge, check_live,
) -> TaskDocument:
    """登记派发后核账。复测期间发布状态变化时停止，不提交决策。"""
    plan = doc.task.plan.plan
    if scope.deadline and datetime.now(timezone.utc) >= scope.deadline:
        return ctx.save(doc, State.BLOCKED, "deadline_exceeded")
    budget = ctx.tracker(doc, scope)
    if budget is None or not budget.limits.max_model_calls or not budget.limits.max_tokens:
        return ctx.save(doc, State.BUDGET_EXHAUSTED, "budget_exhausted")
    if judge is None:
        target = scope.task.snapshot.entity(scope.entity_id)
        judge = RuleBasedRetestJudge(
            target_aliases=(target.canonical_name, *(a.text for a in target.aliases)),
            target_entity_id=scope.entity_id,
            target_asset_ids=frozenset(
                a.asset_id for a in execution.candidate_snapshot.assets
                if a.public_readable and scope.entity_id in a.subject_entity_ids and a.control != "external_read_only"
            ),
        )
    runner = EntityRetestRunner(
        answerer=answerer, judge=judge, config=scope.retest_config(plan),
    )
    doc = ctx.start(doc, "retest")
    timeout = (scope.deadline - datetime.now(timezone.utc)).total_seconds() if scope.deadline else None
    try:
        async with asyncio.timeout(timeout):
            run = await runner.run(
                task=scope.evaluation_task(plan), execution=execution, approval=verification.approval,
                budget=budget, run_id=prefix(doc, scope),
            )
    except RetestAdmissionError as exc:
        return ctx.save(doc, State.BLOCKED, "retest_admission_denied", details={"error": str(exc)})
    except TimeoutError:
        spent = budget.snapshot()
        usage = BudgetUsage(model_calls=spent.model_calls_used, unclassified_tokens=spent.tokens_used,
                            cost_cny=spent.cost_used_cny)
        return ctx.save(doc, State.BLOCKED, "retest_timeout", usage=usage)
    spent = budget.snapshot()
    usage = BudgetUsage(
        model_calls=spent.model_calls_used, unclassified_tokens=spent.tokens_used,
        cost_cny=spent.cost_used_cny,
    )
    try:
        check_live()
    except ReleaseError:
        return ctx.save(doc, State.BLOCKED, "release_changed", usage=usage)
    if budget.requires_reconciliation:
        return ctx.save(doc, State.BLOCKED, "reconciliation_required", usage=usage)
    if (run.stop_reason == "budget_exhausted"
            or spent.tokens_used > spent.max_tokens
            or (spent.max_cost_cny is not None and spent.cost_used_cny > spent.max_cost_cny)):
        return ctx.save(doc, State.BUDGET_EXHAUSTED, "budget_exhausted", usage=usage)
    data = decision_input(
        scope=scope, plan=plan, run=run, verification=verification,
        cost_cny=float(doc.task.usage.cost_cny + usage.cost_cny),
    )
    doc = ctx.save(doc, State.DECIDING, "retested", usage=usage, artifacts={
        "restricted/retest": run.model_dump_json(round_trip=True),
        "decision_input": data.model_dump_json(),
    }, details={"outcome": run.run_status.value})
    return doc
