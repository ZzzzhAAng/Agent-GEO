"""送审、恢复和复测共用的候选凭据校验，无工作流和存储依赖。"""
from __future__ import annotations

from agentgeo.knowledge import EntityOptimizationTask
from agentgeo.measurement.retest.contracts import RetestApproval, snapshot_sha256
from agentgeo.optimization.candidate_access import require_candidate_access
from agentgeo.optimization.execution.contracts import EntityExecutionResult, ExecutionBatchStatus

from .version_checks import check_versions


class CandidateAdmissionError(ValueError):
    """执行候选与冻结任务、授权或整组核验凭据不一致。"""


def validate_candidate(
    *, task: EntityOptimizationTask, execution: EntityExecutionResult, approval: RetestApproval | None,
) -> None:
    """复查凭据、任务授权与实际补丁。"""
    if (
        execution.task_id != task.task_id
        or execution.status != ExecutionBatchStatus.COMPLETED
        or not execution.verification_ready
        or execution.candidate_snapshot is None
    ):
        raise CandidateAdmissionError("只有完整且可核验的执行候选可以通过准入")
    if execution.accepted_snapshot_id != task.snapshot.snapshot_id:
        raise CandidateAdmissionError("执行结果不是基于当前已接受快照")
    if not execution.accepted_snapshot_unchanged:
        raise CandidateAdmissionError("执行结果改变了已接受快照")
    candidate = execution.candidate_snapshot
    if not isinstance(approval, RetestApproval) or approval.status != "approved":
        raise CandidateAdmissionError("没有已批准的独立核验凭据")
    if (
        approval.task_id != task.task_id
        or approval.plan_id != execution.plan_id
        or approval.execution_id != execution.execution_id
        or approval.accepted_snapshot_id != task.snapshot.snapshot_id
        or approval.candidate_snapshot_id != candidate.snapshot_id
    ):
        raise CandidateAdmissionError("核验批准凭据与任务/计划/候选不一致")
    if approval.accepted_snapshot_sha256 != snapshot_sha256(task.snapshot):
        raise CandidateAdmissionError("批准凭据的已接受快照哈希不一致")
    if approval.candidate_snapshot_sha256 != snapshot_sha256(candidate):
        raise CandidateAdmissionError("批准凭据的候选快照哈希不一致")
    try:
        require_candidate_access(execution, task)
    except PermissionError as exc:
        raise CandidateAdmissionError(str(exc)) from exc
    # 两份快照的指纹不包含执行批次中的补丁记录，须另外核对版本链。
    findings, _ = check_versions(task, execution, candidate)
    if findings:
        raise CandidateAdmissionError(findings[0].message)
