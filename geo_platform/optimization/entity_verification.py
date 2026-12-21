"""T08 整组核验与回滚契约。"""
from __future__ import annotations

from enum import Enum
from typing import Self

from pydantic import Field, model_validator

from geo_platform.core import ContractModel, sha256_text
from geo_platform.knowledge import KnowledgeSnapshot
from geo_platform.measurement.retest_contracts import (
    RetestApproval,
    RetestIndexSummary,
)
from geo_platform.measurement.retrieval import RetrievalConfig


class GroupVerificationStatus(str, Enum):
    PASS = "pass"
    REJECT = "reject"
    REVIEW = "review"
    ERROR = "error"


class GroupVerificationFinding(ContractModel):
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    asset_id: str | None = None
    fact_id: str | None = None
    version_id: str | None = None


class RollbackRecord(ContractModel):
    candidate_snapshot_id: str | None = None
    retained_snapshot_id: str = Field(min_length=1)
    retained_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    retained_index: RetestIndexSummary
    discarded_asset_ids: tuple[str, ...] = ()
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_rollback(self) -> Self:
        if len(set(self.discarded_asset_ids)) != len(self.discarded_asset_ids):
            raise ValueError("回滚资产 ID 不能重复")
        if self.retained_index.snapshot_id != self.retained_snapshot_id:
            raise ValueError("回滚索引不属于保留快照")
        if (
            self.retained_index.source_snapshot_sha256
            != self.retained_snapshot_sha256
        ):
            raise ValueError("回滚索引哈希与保留快照不一致")
        return self


class GroupVerificationResult(ContractModel):
    verification_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    status: GroupVerificationStatus
    execution_verifiable: bool
    accepted_snapshot_id: str = Field(min_length=1)
    accepted_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_snapshot_id: str | None = None
    candidate_snapshot_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    approval: RetestApproval | None = None
    findings: tuple[GroupVerificationFinding, ...] = ()
    verified_asset_ids: tuple[str, ...] = ()
    rolled_back: bool
    rollback: RollbackRecord | None = None
    retained_snapshot: KnowledgeSnapshot
    retained_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    retained_index: RetestIndexSummary
    candidate_index: RetestIndexSummary | None = None
    retrieval_config: RetrievalConfig
    semantic_checked: bool
    summary: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if len(set(self.verified_asset_ids)) != len(self.verified_asset_ids):
            raise ValueError("已核验资产 ID 不能重复")
        if self.retained_snapshot.snapshot_id != self.accepted_snapshot_id:
            raise ValueError("保留快照与已接受快照 ID 不一致")
        actual_retained_hash = sha256_text(
            self.retained_snapshot.model_dump_json()
        )
        if (
            actual_retained_hash != self.retained_snapshot_sha256
            or actual_retained_hash != self.accepted_snapshot_sha256
        ):
            raise ValueError("保留快照内容哈希不一致")
        if self.retained_index.snapshot_id != self.accepted_snapshot_id:
            raise ValueError("保留索引不属于已接受快照")
        if (
            self.retained_index.source_snapshot_sha256
            != self.accepted_snapshot_sha256
        ):
            raise ValueError("保留索引哈希与已接受快照不一致")
        if self.candidate_snapshot_id is None:
            if self.candidate_snapshot_sha256 is not None:
                raise ValueError("缺少候选快照时不能提供候选哈希")
            if self.candidate_index is not None:
                raise ValueError("缺少候选快照时不能提供候选索引")
        else:
            if self.candidate_snapshot_sha256 is None:
                raise ValueError("候选快照必须带哈希")
            if self.status == GroupVerificationStatus.PASS:
                if self.candidate_index is None:
                    raise ValueError("通过核验必须有候选索引")
                if self.candidate_index.snapshot_id != self.candidate_snapshot_id:
                    raise ValueError("候选索引不属于候选快照")
                if (
                    self.candidate_index.source_snapshot_sha256
                    != self.candidate_snapshot_sha256
                ):
                    raise ValueError("候选索引哈希不一致")
        if self.status == GroupVerificationStatus.PASS:
            if self.rolled_back or self.rollback is not None:
                raise ValueError("通过核验不应标记回滚")
            if self.approval is None:
                raise ValueError("通过核验必须签发批准凭据")
            if (
                self.approval.task_id != self.task_id
                or self.approval.plan_id != self.plan_id
                or self.approval.execution_id != self.execution_id
                or self.approval.accepted_snapshot_id
                != self.accepted_snapshot_id
                or self.approval.accepted_snapshot_sha256
                != self.accepted_snapshot_sha256
                or self.approval.candidate_snapshot_id
                != self.candidate_snapshot_id
                or self.approval.candidate_snapshot_sha256
                != self.candidate_snapshot_sha256
                or self.approval.status != "approved"
            ):
                raise ValueError("批准凭据与核验对象不一致")
        else:
            if not self.rolled_back or self.rollback is None:
                raise ValueError("未通过核验必须记录整组回滚")
            if self.approval is not None:
                raise ValueError("未通过核验不能签发批准凭据")
            if self.rollback.retained_snapshot_id != self.retained_snapshot.snapshot_id:
                raise ValueError("回滚保留快照 ID 不一致")
            if (
                self.rollback.retained_snapshot_sha256
                != self.retained_snapshot_sha256
            ):
                raise ValueError("回滚保留快照哈希不一致")
            if self.rollback.retained_index != self.retained_index:
                raise ValueError("回滚索引与结果保留索引不一致")
        return self
