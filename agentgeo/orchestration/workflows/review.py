"""生成整组送审差异，恢复后复核候选及人工审批。"""
from __future__ import annotations

from agentgeo.optimization import EntityExecutionResult, EntityGroupVerifier, GroupVerificationResult
from agentgeo.projects import (
    ApprovalError,
    ProjectTaskState as State,
    ReleaseError,
    ReviewRecord,
    TaskDocument,
)

from ..context import WorkflowContext, artifact
from ..sandbox import asset_versions, group_patch
from ..scope import EntityRunScope


def submit(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, execution, verification, attempt, step):
    """核对当前生效的基版，冻结整组差异后提交人工审核。"""
    try:
        patch = group_patch(scope, execution, verification)
        reviews, key = ctx.sandbox.reviews(scope, patch)
        project = doc.task.plan.plan.project.project_id
        with ctx.sandbox.releases(
            project, scope.entity_id, reviews, base_hash=verification.accepted_snapshot_sha256,
        ) as releases:
            releases.assert_asset_base(asset_versions(scope.task.snapshot))
            step["artifacts"]["base_release"] = releases.current_version_hash or ""
    except (ApprovalError, ReleaseError, ValueError) as exc:
        step["details"]["error"] = str(exc)
        return ctx.save(doc, State.BLOCKED, "review_blocked", **step)
    step["artifacts"].update({
        "review": reviews.review(key).model_dump_json(), "approved_attempt": str(attempt),
        "review_patch": patch.model_dump_json(),
    })
    return ctx.save(doc, State.REVIEWING, "submitted_for_review", **step)


def restore(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *, approved=True, recheck=True):
    attempt = int(doc.artifacts["approved_attempt"])
    execution = EntityExecutionResult.model_validate(artifact(doc, "execution", attempt=attempt))
    verification = GroupVerificationResult.model_validate(
        artifact(doc, "verification", attempt=attempt)
    )
    patch = group_patch(scope, execution, verification)
    if patch.model_dump_json() != doc.artifacts["review_patch"]:
        raise ApprovalError("审核后补丁已变化")
    if recheck:
        scope.validate_plan(doc.task.plan.plan)
        verifier = EntityGroupVerifier(retrieval_config=verification.retrieval_config)
        findings, _ = verifier.deterministic_checks(
            task=scope.task, execution=execution, candidate=execution.candidate_snapshot,
        )
        if findings:
            raise ApprovalError(f"候选未通过当前核验规则，须重新送审。{findings[0].message}")
    record = ReviewRecord.model_validate_json(doc.artifacts["approval" if approved else "review"])
    service, _ = ctx.sandbox.reviews(scope, patch, record)
    if approved:
        service.assert_version_approved(record.version_hash)
    return execution, verification, service, record


def record_review(
    ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *,
    review_id: str, actor: str, approve: bool, note: str,
) -> TaskDocument:
    _, _, reviews, record = restore(ctx, doc, scope, approved=False, recheck=approve)
    if review_id != record.review_id:
        raise ApprovalError("审核单不匹配或无审批权限")
    if approve:
        ctx.sandbox.check_base(doc.task.plan.plan.project.project_id, scope)
        reviews.approve(review_id, actor, note=note)
    else:
        reviews.reject(review_id, note, actor=actor)
    return ctx.save(
        doc, State.AWAITING_PUBLISH if approve else State.BLOCKED,
        "candidate_approved" if approve else "candidate_rejected", actor=actor,
        artifacts={"approval": reviews.review(review_id).model_dump_json()},
        details={"review_id": review_id},
    )
