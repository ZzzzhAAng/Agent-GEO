"""汇总整组规则与语义核验，签发复测凭据或记录整组回滚。"""
from __future__ import annotations

from agentgeo.core import sha256_text
from agentgeo.knowledge import EntityOptimizationTask, KnowledgeSnapshot
from agentgeo.llm import BudgetExceeded, BudgetLedger, BudgetTracker
from agentgeo.measurement import RetestApproval, RetrievalConfig, build_frozen_corpus
from agentgeo.measurement.retest.corpus import index_summary
from agentgeo.optimization.candidate_access import require_candidate_access
from agentgeo.optimization.execution.contracts import EntityExecutionResult, ExecutionBatchStatus

from .consistency_checks import check_consistency
from .fact_checks import check_facts
from .version_checks import check_versions
from .contracts import (
    GroupSemanticVerifier,
    GroupVerificationFinding,
    GroupVerificationResult,
    GroupVerificationStatus,
    RollbackRecord,
    finding,
)


class EntityGroupVerifier:
    def __init__(
        self,
        *,
        semantic_verifier: GroupSemanticVerifier | None = None,
        retrieval_config: RetrievalConfig | None = None,
        require_semantic: bool = False,
    ):
        self._semantic_verifier = semantic_verifier
        self._retrieval_config = retrieval_config or RetrievalConfig()
        self._require_semantic = require_semantic

    @staticmethod
    def _changed_asset_ids(
        accepted: KnowledgeSnapshot, candidate: KnowledgeSnapshot
    ) -> tuple[str, ...]:
        accepted_assets = {item.asset_id: item for item in accepted.assets}
        candidate_assets = {item.asset_id: item for item in candidate.assets}
        changed = {
            asset_id
            for asset_id in set(accepted_assets) | set(candidate_assets)
            if accepted_assets.get(asset_id) != candidate_assets.get(asset_id)
        }
        return tuple(sorted(changed))

    def deterministic_checks(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        candidate: KnowledgeSnapshot,
    ) -> tuple[list[GroupVerificationFinding], tuple[str, ...]]:
        """首次核验和恢复待办时共用，仅读取已冻结数据，不调用模型。"""
        findings = []
        if candidate != execution.candidate_snapshot:
            findings.append(finding("execution_snapshot_mismatch", "核验候选不是执行记录绑定的快照。"))
        try:
            require_candidate_access(execution, task)
        except PermissionError as exc:
            findings.append(finding("candidate_permission_denied", str(exc)))
        versions, changed_ids = check_versions(task, execution, candidate)
        findings.extend(versions)
        findings.extend(check_facts(task, execution, candidate))
        findings.extend(check_consistency(task, candidate, self._retrieval_config))
        unique = {
            (item.code, item.message, item.asset_id, item.fact_id, item.version_id): item
            for item in findings
        }
        ordered = tuple(
            sorted(
                unique.values(),
                key=lambda item: (
                    item.code,
                    item.asset_id or "",
                    item.fact_id or "",
                    item.message,
                ),
            )
        )
        return list(ordered), changed_ids

    async def verify(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> GroupVerificationResult:
        accepted = task.snapshot
        accepted_hash = sha256_text(accepted.model_dump_json())
        retained_corpus = build_frozen_corpus(
            snapshot=accepted,
            as_of=task.as_of,
            config=self._retrieval_config,
        )
        retained_index = index_summary(retained_corpus)
        task_match = (
            execution.task_id == task.task_id
            and execution.accepted_snapshot_id == accepted.snapshot_id
            and execution.accepted_snapshot_unchanged
        )
        candidate = execution.candidate_snapshot if task_match else None
        candidate_hash = (
            sha256_text(candidate.model_dump_json())
            if candidate is not None
            else None
        )
        candidate_index = None
        if candidate is not None:
            candidate_corpus = build_frozen_corpus(
                snapshot=candidate,
                as_of=task.as_of,
                config=self._retrieval_config,
            )
            candidate_index = index_summary(candidate_corpus)
        findings: list[GroupVerificationFinding] = []
        execution_verifiable = (
            task_match
            and execution.status == ExecutionBatchStatus.COMPLETED
            and execution.verification_ready
            and candidate is not None
        )
        if not task_match:
            findings.append(
                finding(
                    "execution_snapshot_mismatch",
                    "执行结果与任务或已接受快照不一致。",
                )
            )
        elif not execution_verifiable:
            findings.append(
                finding(
                    "execution_not_verifiable",
                    "执行批次不完整、未就绪或缺少候选快照。",
                )
            )
        changed_ids: tuple[str, ...] = ()
        if execution_verifiable and candidate is not None:
            findings, changed_ids = self.deterministic_checks(
                task=task,
                execution=execution,
                candidate=candidate,
            )
        semantic_checked = False
        semantic_label = "none"
        if self._semantic_verifier is not None:
            semantic_label = getattr(
                self._semantic_verifier,
                "verifier_version",
                type(self._semantic_verifier).__name__,
            )
        if findings and all(item.code == "fact_binding_uncertain" for item in findings):
            status = GroupVerificationStatus.REVIEW
        elif findings:
            status = (
                GroupVerificationStatus.ERROR
                if any(
                    item.code
                    in {
                        "execution_snapshot_mismatch",
                        "execution_not_verifiable",
                    }
                    for item in findings
                )
                else GroupVerificationStatus.REJECT
            )
        elif self._semantic_verifier is not None and candidate is not None:
            try:
                view, scoped = execution.model_inputs(task, getattr(self._semantic_verifier, "model_id", None))
                semantic_checked = True
                decision = await self._semantic_verifier.verify(
                    task=view,
                    accepted_snapshot=view.snapshot,
                    candidate_snapshot=scoped.candidate_snapshot,
                    execution=scoped,
                    budget=budget,
                )
                if decision.status == "pass":
                    status = GroupVerificationStatus.PASS
                elif decision.status == "reject":
                    status = GroupVerificationStatus.REJECT
                    findings.extend(
                        finding("semantic_reject", reason)
                        for reason in decision.reasons
                    )
                else:
                    status = GroupVerificationStatus.REVIEW
                    findings.extend(
                        finding("semantic_review", reason)
                        for reason in decision.reasons
                    )
            except PermissionError as exc:
                status = GroupVerificationStatus.REVIEW
                findings.append(finding("model_permission_denied", str(exc)))
            except BudgetExceeded as exc:
                status = GroupVerificationStatus.ERROR
                findings.append(
                    finding(
                        "verification_budget_exhausted", str(exc)
                    )
                )
            except Exception as exc:
                status = GroupVerificationStatus.ERROR
                findings.append(
                    finding(
                        "semantic_verifier_error",
                        f"{type(exc).__name__}: {exc}",
                    )
                )
        elif self._require_semantic:
            status = GroupVerificationStatus.REVIEW
            findings.append(
                finding(
                    "semantic_verifier_required",
                    "任务要求独立语义核验，但未配置语义核验器。",
                )
            )
        else:
            status = GroupVerificationStatus.PASS
        if status == GroupVerificationStatus.PASS:
            if not execution_verifiable:
                raise RuntimeError("内部错误：不可验证执行不能通过核验")
            if candidate is None or candidate_index is None:
                raise RuntimeError("内部错误：通过核验缺少候选快照")
        findings_tuple = tuple(
            sorted(
                findings,
                key=lambda item: (
                    item.code,
                    item.asset_id or "",
                    item.fact_id or "",
                    item.message,
                ),
            )
        )
        verification_id = "verify-" + sha256_text(
            "|".join(
                [
                    task.task_id,
                    execution.plan_id,
                    execution.execution_id,
                    accepted_hash,
                    candidate_hash or "",
                    self._retrieval_config.model_dump_json(),
                    status.value,
                    semantic_label,
                    *(item.code for item in findings_tuple),
                ]
            )
        )[:20]
        approval = None
        if status == GroupVerificationStatus.PASS:
            assert candidate is not None
            assert candidate_hash is not None
            approval = RetestApproval(
                approval_id="approval-" + verification_id,
                task_id=task.task_id,
                plan_id=execution.plan_id,
                execution_id=execution.execution_id,
                accepted_snapshot_id=accepted.snapshot_id,
                accepted_snapshot_sha256=accepted_hash,
                candidate_snapshot_id=candidate.snapshot_id,
                candidate_snapshot_sha256=candidate_hash,
                verification_record_id=verification_id,
                status="approved",
            )
        rolled_back = status != GroupVerificationStatus.PASS
        rollback = None
        discarded_ids = (
            self._changed_asset_ids(accepted, candidate)
            if candidate is not None
            else ()
        )
        if rolled_back:
            reason = (
                findings_tuple[0].message
                if findings_tuple
                else "候选未通过独立核验"
            )
            rollback = RollbackRecord(
                candidate_snapshot_id=(
                    candidate.snapshot_id if candidate is not None else None
                ),
                retained_snapshot_id=accepted.snapshot_id,
                retained_snapshot_sha256=accepted_hash,
                retained_index=retained_index,
                discarded_asset_ids=discarded_ids,
                reason=reason,
            )
        summary = (
            "整组核验通过，签发批准凭据；已接受快照未改变，候选等待复测。"
            if status == GroupVerificationStatus.PASS
            else f"整组核验未通过（{status.value}）："
            f"{len(findings_tuple)} 项发现，保留已接受快照并丢弃候选。"
        )
        return GroupVerificationResult(
            verification_id=verification_id,
            task_id=task.task_id,
            plan_id=execution.plan_id,
            execution_id=execution.execution_id,
            status=status,
            execution_verifiable=execution_verifiable,
            accepted_snapshot_id=accepted.snapshot_id,
            accepted_snapshot_sha256=accepted_hash,
            candidate_snapshot_id=(
                candidate.snapshot_id if candidate is not None else None
            ),
            candidate_snapshot_sha256=candidate_hash,
            approval=approval,
            findings=findings_tuple,
            verified_asset_ids=changed_ids,
            rolled_back=rolled_back,
            rollback=rollback,
            retained_snapshot=accepted,
            retained_snapshot_sha256=accepted_hash,
            retained_index=retained_index,
            candidate_index=candidate_index,
            retrieval_config=self._retrieval_config,
            semantic_checked=semantic_checked,
            summary=summary,
        )
