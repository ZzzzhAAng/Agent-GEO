"""沙箱发布、核实生效版本和人工回滚。"""
from __future__ import annotations

import json

from agentgeo.projects import ApprovalService, ProjectTaskState as State, ReleaseError, TaskDocument

from ..context import WorkflowContext
from ..sandbox import asset_versions, release_changes
from ..scope import EntityRunScope
from .review import restore


def publish(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *, actor: str):
    """移动沙箱指针，生效探测失败可用同一发布单重试。"""
    task_id = doc.task.task_id
    execution, _, approvals, record = restore(ctx, doc, scope)
    try:
        execution.require_candidate_access(scope.task, publish=True)
    except PermissionError as exc:
        raise ReleaseError(str(exc)) from exc
    project = doc.task.plan.plan.project.project_id
    with ctx.sandbox.releases(
        project, scope.entity_id, approvals, base_hash=doc.artifacts["base_release"],
    ) as releases:
        changes = release_changes(scope, execution)
        found = [r for r in releases.releases() if r.task_id == task_id]
        if found:
            release_id = found[-1].release_id
            if (releases.current_version_hash != record.version_hash
                    or found[-1].version_hash != record.version_hash
                    or found[-1].asset_changes != changes):
                raise ReleaseError("历史发布单已失效")
        else:
            if doc.task.state != State.AWAITING_PUBLISH or "release_id" in doc.artifacts:
                raise ReleaseError("发布历史缺失")
            if (releases.current_version_hash or "") != doc.artifacts["base_release"]:
                raise ReleaseError("送审期间生效版本已变化，须重新核对基版")
            releases.assert_asset_base(asset_versions(scope.task.snapshot))
            release_id = releases.publish(
                record.version_hash, actor, previous_version_hash=doc.artifacts["base_release"],
                task_id=task_id, asset_changes=changes,
            )
        live = releases.verify_live(release_id)
        receipt = releases.release(release_id)
    if "release_id" not in doc.artifacts:
        doc = ctx.save(doc, State.AWAITING_PUBLISH, "sandbox_published",
                         actor=actor, artifacts={"release_id": release_id})
    if not live:
        if doc.task.state != State.AWAITING_PUBLISH:
            raise ReleaseError("已登记的发布版本未通过生效复核")
        return ctx.save(doc, State.AWAITING_PUBLISH, "live_probe_failed", actor=actor)
    if doc.task.state == State.AWAITING_PUBLISH:
        doc = ctx.save(doc, State.LIVE_VERIFIED, "sandbox_verified", actor=actor,
                         artifacts={"release": receipt.model_dump_json()})
    if doc.task.state == State.LIVE_VERIFIED:
        doc = ctx.save(doc, State.WAITING_RETEST, "waiting_retest")
    return doc


def rollback(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *, actor: str, reason: str):
    project = doc.task.plan.plan.project.project_id
    key = doc.artifacts["release_id"]
    # 回滚不依赖待撤稿事实在今天仍然有效。
    with ctx.sandbox.releases(project, scope.entity_id, ApprovalService()) as releases:
        receipt = releases.release(key)
        if receipt.version_hash != json.loads(doc.artifacts["release"])["version_hash"]:
            raise ReleaseError("发布版本不一致")
        if receipt.status != "rolled_back":
            releases.rollback(key, doc.artifacts["base_release"], actor=actor, reason=reason)
        if not releases.verify_rollback(key):
            raise ReleaseError("回滚版本尚未核实，禁止继续复测")
        result = releases.release(key)
    if "rollback" in doc.artifacts:
        return doc
    target = State.REPORTED if doc.task.state == State.REPORTED else State.BLOCKED
    return ctx.save(
        doc, target, "rollback_verified", actor=actor,
        artifacts={"rollback": result.model_dump_json()}, details={"reason": reason},
    )


def check_live(ctx: WorkflowContext, doc, scope, approvals, record, execution):
    project = doc.task.plan.plan.project.project_id
    with ctx.sandbox.releases(project, scope.entity_id, approvals) as releases:
        key = doc.artifacts["release_id"]
        receipt = releases.release(key)
        if (receipt.version_hash != record.version_hash or receipt.task_id != doc.task.task_id
                or receipt.asset_changes != release_changes(scope, execution)
                or not releases.verify_live(key)):
            raise ReleaseError("当前沙箱版本或生效凭据失效")
        releases.assert_retest_allowed(key)
        releases.assert_asset_base(asset_versions(execution.candidate_snapshot))
