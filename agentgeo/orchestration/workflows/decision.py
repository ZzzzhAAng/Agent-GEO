"""从独立复测结果构造决策输入并复核门槛。"""
from __future__ import annotations

from statistics import fmean

from agentgeo.agents import ComparisonAnalysis, DecisionInput, DecisionVerificationResult
from agentgeo.measurement import RetestRunResult
from agentgeo.measurement.metrics.comparison import paired_interval, summarize_metric
from agentgeo.optimization import GroupVerificationResult
from agentgeo.projects import ProjectTaskState as State, TaskDocument, TaskPlan, TaskTransitionError

from ..context import AgentType, WorkflowContext, encode_json
from ..scope import EntityRunScope


def decision_input(
    *, scope: EntityRunScope, plan: TaskPlan, run: RetestRunResult,
    verification: GroupVerificationResult, cost_cny: float,
) -> DecisionInput:
    scope.validate_plan(plan)
    if (not verification.approval or verification.approval.approval_id != run.approval_id
            or verification.execution_id != run.execution_id or scope.task.task_id != run.task_id):
        raise ValueError("决策输入与核验凭据不一致")
    if (run.baseline_index.source_snapshot_sha256 != verification.accepted_snapshot_sha256
            or run.candidate_index.source_snapshot_sha256 != verification.candidate_snapshot_sha256
            or run.plan_id != verification.plan_id or run.task_id != verification.task_id):
        raise ValueError("复测索引或任务与核验快照不一致")
    primary = plan.metrics.primary_metric
    results = {
        spec.metric_id: summarize_metric(
            spec, plan, run, repeats=scope.task.measurement_plan.repeats, judge_version=scope.judge_version,
        )
        for spec in (primary, *plan.metrics.protection_metrics, *plan.metrics.secondary_metrics)
    }
    metric = results[primary.metric_id]
    failures = []
    regressions = []
    for guard in plan.metrics.protection_metrics:
        item = results[guard.metric_id]
        if not item.complete:
            failures.append(guard.metric_id)
        elif fmean(item.deltas) * (1 if guard.higher_is_better else -1) < 0:
            failures.append(guard.metric_id)
            regressions.append(guard.metric_id)
    low, high = paired_interval(metric.deltas)
    sufficient = (
        metric.complete and low is not None and run.run_status == "completed"
        and len(run.judge_versions) == 1 and run.model_versions == (plan.channel.model_id,)
    )
    return DecisionInput(
        decision_id=f"decision-{scope.run_id}",
        baseline_metrics={k: v.before for k, v in results.items() if v.before is not None},
        candidate_metrics={k: v.after for k, v in results.items() if v.after is not None},
        verification_results=(DecisionVerificationResult(query_id=scope.entity_id, status="pass"),),
        business_thresholds=scope.thresholds, candidate_cost_cny=cost_cny,
        comparison_analysis=ComparisonAnalysis(
            baseline_name="accepted", candidate_name="sandbox", metric=primary.metric_id,
            n_pairs=metric.paired, higher_is_better=primary.higher_is_better,
            pair_coverage=metric.paired / metric.planned if metric.planned else 0,
            mean_delta_pp=fmean(metric.deltas) if metric.deltas else None,
            ci95_low_pp=low, ci95_high_pp=high, regressed_count=metric.regressed,
            protection_failures=tuple(failures),
            protection_regressions=tuple(regressions),
            evidence_status="sufficient" if sufficient else "insufficient",
        ),
        failure_attribution=([{
            "category": "measurement_failure", "count": metric.planned - metric.paired,
        }] if metric.planned > metric.paired else []),
    )


async def recommend(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, verification) -> TaskDocument:
    """恢复时核对受限复测记录，仅将匹配的摘要派发给决策角色。"""
    plan = doc.task.plan.plan
    data = DecisionInput.model_validate_json(doc.artifacts["decision_input"])
    run = RetestRunResult.model_validate_json(doc.artifacts["restricted/retest"])
    if data != decision_input(
        scope=scope, plan=plan, run=run, verification=verification,
        cost_cny=float(doc.task.usage.cost_cny),
    ):
        raise TaskTransitionError("决策摘要不再匹配复测与冻结门槛")
    doc, result, step = await ctx.dispatch(
        doc, scope, AgentType.DECISION, {"decision_input": data},
    )
    if step:
        step["details"]["outcome"] = result.action
        step["details"]["evidence_refs"] = encode_json([run.retest_id, verification.verification_id])
        doc = ctx.save(doc, State.REPORTED, "decision_recommended", **step)
    return doc
