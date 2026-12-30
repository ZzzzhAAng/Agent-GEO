"""本地人工审批与沙箱指针。不同项目和实体使用独立发布历史。"""
from __future__ import annotations

import json

from agentgeo.optimization import EntityExecutionResult, GroupVerificationResult
from agentgeo.optimization.verification.admission import CandidateAdmissionError, validate_candidate
from agentgeo.projects import (
    ApprovalError, ApprovalService, ContentPatch, ReviewRecord, change_set_from_patch,
)
from agentgeo.projects.release import AssetFingerprint, ReleasedAsset
from agentgeo.projects.release_store import SandboxReleaseStore

from .scope import EntityRunScope


def asset_versions(snapshot) -> dict[str, AssetFingerprint]:
    return {
        asset.asset_id: AssetFingerprint(
            version_id=asset.active_version_id, content_sha256=asset.active_version.content_sha256,
        )
        for asset in snapshot.assets
    }


def release_changes(scope: EntityRunScope, execution: EntityExecutionResult) -> tuple[ReleasedAsset, ...]:
    before = asset_versions(scope.task.snapshot)
    after = asset_versions(execution.candidate_snapshot)
    return tuple(
        ReleasedAsset(asset_id=key, before=before.get(key), after=after[key])
        for key in sorted({patch.asset_id for patch in execution.patch_records})
    )


def group_patch(scope: EntityRunScope, execution: EntityExecutionResult,
                verification: GroupVerificationResult) -> ContentPatch:
    approval = verification.approval
    if not approval or verification.status != "pass" or approval.verification_record_id != verification.verification_id:
        raise ApprovalError("整组核验未通过或缺少对应凭据")
    try:
        validate_candidate(task=scope.task, execution=execution, approval=approval)
    except CandidateAdmissionError as exc:
        raise ApprovalError(str(exc)) from exc
    changed = {change.asset_id for change in release_changes(scope, execution)}
    if changed != set(verification.verified_asset_ids):
        raise ApprovalError("核验范围与送审变更组不一致")
    if not changed:
        raise ApprovalError("没有可送审的候选变更")

    def contents(snapshot):
        return json.dumps({
            asset.asset_id: asset.active_version.model_dump(mode="json")
            for asset in snapshot.assets if asset.asset_id in changed
        }, sort_keys=True, ensure_ascii=False)

    return ContentPatch(
        patch_id=f"{scope.run_id}-{execution.execution_id}", entity_id=scope.entity_id,
        asset_id=f"group-{scope.entity_id}", from_version_id=scope.task.snapshot.snapshot_id,
        to_version_id=execution.candidate_snapshot.snapshot_id,
        from_content=contents(scope.task.snapshot), to_content=contents(execution.candidate_snapshot),
        fact_ids=tuple(sorted({key for patch in execution.patch_records for key in patch.fact_ids})),
        summary=execution.summary,
    )


class Sandbox:
    def __init__(self, store, approvers, publishers, live_probe):
        self.store = SandboxReleaseStore(store)
        self.approvers = approvers
        self.publishers = publishers
        self.probe = live_probe

    def check_base(self, project_id: str, scope: EntityRunScope) -> None:
        with self.releases(project_id, scope.entity_id, ApprovalService()) as releases:
            releases.assert_asset_base(asset_versions(scope.task.snapshot))

    def reviews(self, scope, patch, record: ReviewRecord | None = None):
        """恢复时按已签审核记录核对完整候选，不接受外部传入的发布哈希。"""
        service = ApprovalService(allowed_approvers=self.approvers)
        change = change_set_from_patch(patch)
        review_id = service.submit_for_review(
            change, scope.task.facts_for_generation(), patch, submitted_by="enterprise-master",
            now=record.submitted_at if record else None,
        )
        if record:
            if record.status == "approved":
                service.approve(review_id, record.decided_by, now=record.decided_at, note=record.decision_reason)
            if service.review(review_id) != record:
                raise ApprovalError("审核记录与实体、事实或候选版本不一致")
        return service, review_id

    def releases(self, project_id: str, entity_id: str, approvals, *, base_hash=None):
        return self.store.releases(
            project_id, entity_id, approvals, allowed_publishers=self.publishers,
            live_probe=self.probe, initial_version_hash=base_hash,
        )
