"""开发题诊断、规划、受限生成、独立核验与一次修订。"""
from __future__ import annotations

from pydantic import TypeAdapter

from agentgeo.core import sha256_text
from agentgeo.core.protocols import LOCAL_EDIT_TOOLS
from agentgeo.knowledge import EntityAction
from agentgeo.measurement import DiagnosisResult
from agentgeo.optimization import EntityExecutionResult, EntityOptimizationPlan, GroupVerificationResult
from agentgeo.projects import (
    NoActionReason,
    ProjectTaskState as State,
    TaskDocument,
    TaskTransitionError,
    new_no_action_record,
)

from ..context import AgentType, WorkflowContext, artifact, encode_json
from ..scope import EntityRunScope
from .baseline import load_answers
from .review import submit


_DIAGNOSES = TypeAdapter(tuple[DiagnosisResult, ...])


async def diagnose(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope):
    doc, diagnoses, step = await ctx.dispatch(doc, scope, AgentType.DIAGNOSIS, {
        "answers": load_answers(doc),
        "fact_ids": scope.relevant_fact_ids, "measurement_mode": scope.measurement_mode,
    })
    if not step:
        return doc
    step["details"]["evidence_refs"] = encode_json([d.answer_id for d in diagnoses])
    return ctx.save(doc, State.PLANNING, "diagnosed", **step)


async def plan_actions(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope):
    diagnoses = _DIAGNOSES.validate_python(artifact(doc, "diagnoses"))
    metrics = doc.task.plan.plan.metrics
    doc, plan, step = await ctx.dispatch(
        doc, scope, AgentType.STRATEGY_PLANNING, {
            "diagnoses": diagnoses, "edit_tool": scope.edit_tool,
            "allowed_edit_tools": (scope.edit_permissions(doc.task.plan.plan)
                                   if EntityAction.EDIT_EXISTING_ASSET in scope.task.allowed_actions else frozenset()),
            "entity_metrics": tuple(m.metric_id for m in (metrics.primary_metric, *metrics.protection_metrics)),
        },
    )
    if not step:
        return doc
    step["details"]["outcome"] = plan.status.value
    step["details"]["action_plan_sha256"] = sha256_text(plan.model_dump_json(round_trip=True))
    step["details"]["evidence_refs"] = encode_json([d.answer_id for d in diagnoses])
    if (plan.status in {"needs_review", "blocked", "measurement_failed"}
            and scope.task.allowed_actions != {EntityAction.OBSERVE}):
        return ctx.save(doc, State.BLOCKED, "planning_blocked", **step)
    if not plan.actions or all(a.action_type == "observe" for a in plan.actions):
        records = [
            new_no_action_record(
                record_id=f"observe-{d.answer_id}", entity_id=scope.entity_id,
                query_id=d.query_id, reason=(
                    NoActionReason.INSUFFICIENT_EVIDENCE if d.gaps or d.status != "complete"
                    else NoActionReason.NO_GAP
                ),
                reason_text=plan.summary, evidence_refs=(d.answer_id,),
            ).model_dump(mode="json") for d in diagnoses
        ]
        step["artifacts"]["observations"] = encode_json(records)
        return ctx.save(doc, State.OBSERVING, "observation_scheduled", **step)
    return ctx.save(doc, State.GENERATING, "planned", **step)


async def generate(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, attempt: int):
    """修订限用前一次的退稿和对应核验反馈，并检查当前写作模型权限。"""
    plan = EntityOptimizationPlan.model_validate(artifact(doc, "plan"))
    if scope.edit_tool == "auto" and not any(
        e.action == "planned" and e.details.get("action_plan_sha256") for e in doc.events
    ):
        raise TaskTransitionError("自动选择缺少冻结的行动计划")
    inputs = {"plan": plan}
    if attempt > 1:
        prior = EntityExecutionResult.model_validate(artifact(doc, "execution", attempt=attempt - 1))
        feedback = GroupVerificationResult.model_validate(
            artifact(doc, "verification", attempt=attempt - 1)
        )
        if feedback.status != "reject" or feedback.execution_id != prior.execution_id:
            raise TaskTransitionError("修订依据与上次核验不一致")
        try:
            writer = ctx.models.get(AgentType.OPTIMIZATION)
            _, revision = prior.model_inputs(scope.task, getattr(writer, "model", None))
        except PermissionError:
            return ctx.save(doc, State.BLOCKED, "revision_permission_denied")
        inputs["revisions"] = {
            patch.asset_id: {
                "rejected_content": revision.candidate_snapshot.asset(patch.asset_id).active_version.content,
                "findings": [f.model_dump(mode="json") for f in feedback.findings
                             if f.asset_id in (None, patch.asset_id)],
            }
            for patch in prior.patch_records
        }
    doc, execution, step = await ctx.dispatch(
        doc, scope, AgentType.OPTIMIZATION, inputs, attempt,
    )
    if not step:
        return doc
    step["details"]["outcome"] = execution.status.value
    step["details"]["evidence_refs"] = encode_json([a.action_id for a in plan.actions])
    if execution.status == "skipped" and all(
        a.reason == "no_content_change" for a in execution.actions
    ):
        records = [
            new_no_action_record(
                record_id=f"observe-{item.answer_id}", entity_id=scope.entity_id,
                query_id=item.query_id, reason=NoActionReason.NO_CONTENT_CHANGE,
                reason_text="候选与生效内容一致，没有新增干预，转入自然观察。",
                evidence_refs=(item.answer_id, execution.execution_id),
            ).model_dump(mode="json")
            for item in _DIAGNOSES.validate_python(artifact(doc, "diagnoses"))
        ]
        step["artifacts"]["observations"] = encode_json(records)
        return ctx.save(doc, State.OBSERVING, "no_content_change", **step)
    if attempt > 1 and execution.candidate_snapshot is not None:
        revised = {p.asset_id: execution.candidate_snapshot.asset(p.asset_id).active_version.content_sha256
                   for p in execution.patch_records}
        rejected = {p.asset_id: prior.candidate_snapshot.asset(p.asset_id).active_version.content_sha256
                    for p in prior.patch_records}
        if revised == rejected:
            return ctx.save(doc, State.BLOCKED, "unchanged_rejected_patch", **step)
    if execution.status != "completed" or execution.evidence_requests:
        return ctx.save(doc, State.BLOCKED, "manual_evidence_or_execution_review", **step)
    return ctx.save(doc, State.VERIFYING, "generated", **step)


async def verify(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, attempt: int):
    execution = EntityExecutionResult.model_validate(artifact(doc, "execution", attempt=attempt))
    doc, verification, step = await ctx.dispatch(
        doc, scope, AgentType.VERIFICATION, {"execution": execution}, attempt,
    )
    if not step:
        return doc
    step["details"]["evidence_refs"] = encode_json([
        execution.execution_id, *(t.ticket_id for t in execution.correction_tickets),
    ])
    if not verification:
        step["details"]["outcome"] = "draft_only"
        return ctx.save(doc, State.BLOCKED, "external_correction_review", **step)
    step["details"]["outcome"] = verification.status.value
    if (verification.status == "reject" and attempt < 2 and verification.findings
            and not any(f.code == "candidate_permission_denied" for f in verification.findings)
            and any(a.action_type == "edit_existing_asset" and not a.excerpts
                    and (a.edit_tool or scope.edit_tool) not in LOCAL_EDIT_TOOLS
                    for a in execution.actions)
            and doc.task.usage.rounds < scope.task.budget.max_rounds
            and doc.task.usage.tool_calls < scope.task.budget.max_tool_calls):
        return ctx.save(doc, State.GENERATING, "verification_rejected", **step)
    if verification.status != "pass" or not verification.approval:
        return ctx.save(doc, State.BLOCKED, "verification_blocked", **step)
    return submit(ctx, doc, scope, execution, verification, attempt, step)
