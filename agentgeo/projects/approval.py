"""R3 审核与版本绑定（确定性服务）。

把候选补丁（ChangeSet + ContentPatch）提交人工审核；批准时把「实体 + 事实库
摘要 + 补丁摘要」绑定为 version_hash。任意一项变化都会得到不同的哈希，
旧批准自然失效，必须重新提交审核。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from typing import Sequence

from pydantic import Field, model_validator

from agentgeo.core import ContractModel, Fact, sha256_text


class ApprovalError(RuntimeError):
    """审核或版本绑定的业务错误。"""


class ReviewStateError(ApprovalError):
    """审核单状态不允许该操作。"""


class ApprovalPermissionError(ApprovalError):
    """审批人无权限。"""


class VersionNotApprovedError(ApprovalError):
    """版本哈希没有对应的已批准审核单。"""


class ReviewStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


def _canonical(payload: object) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


class ContentPatch(ContractModel):
    """候选补丁：一个资产从旧版本内容到新版本内容的替换。"""

    patch_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    from_version_id: str = Field(min_length=1)
    to_version_id: str = Field(min_length=1)
    from_content: str = Field(min_length=1)
    to_content: str = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    summary: str = ""

    @model_validator(mode="after")
    def _validate_patch(self) -> "ContentPatch":
        if len(set(self.fact_ids)) != len(self.fact_ids):
            raise ValueError("fact_ids 不能重复")
        if self.from_content == self.to_content:
            raise ValueError("补丁前后内容相同")
        if self.from_version_id == self.to_version_id:
            raise ValueError("补丁前后版本 ID 不能相同")
        return self


class ChangeSet(ContractModel):
    """一次待审的实体信息变更描述（由 ContentPatch 派生）。"""

    change_set_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    from_version_id: str = Field(min_length=1)
    to_version_id: str = Field(min_length=1)
    from_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    to_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    patch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fact_ids: tuple[str, ...] = ()
    summary: str = ""


class ReviewRecord(ContractModel):
    review_id: str = Field(min_length=1)
    change_set: ChangeSet
    facts_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: ReviewStatus
    submitted_by: str = Field(min_length=1)
    submitted_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str = ""
    version_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )


def content_patch_sha256(patch: ContentPatch) -> str:
    return sha256_text(
        _canonical(
            {
                "entity_id": patch.entity_id,
                "asset_id": patch.asset_id,
                "from_version_id": patch.from_version_id,
                "to_version_id": patch.to_version_id,
                "from_content_sha256": sha256_text(patch.from_content),
                "to_content_sha256": sha256_text(patch.to_content),
                "fact_ids": list(patch.fact_ids),
            }
        )
    )


def facts_sha256(facts: Sequence[Fact]) -> str:
    rows = [
        fact.model_dump(mode="json")
        for fact in sorted(facts, key=lambda item: item.fact_id)
    ]
    return sha256_text(_canonical(rows))


def version_hash_for(
    *, entity_id: str, facts_sha: str, patch_sha: str
) -> str:
    """版本哈希 = 实体 + 事实库摘要 + 补丁摘要。"""
    return sha256_text(
        _canonical(
            {
                "entity_id": entity_id,
                "facts_sha256": facts_sha,
                "patch_sha256": patch_sha,
            }
        )
    )


def change_set_from_patch(
    patch: ContentPatch, *, change_set_id: str | None = None
) -> ChangeSet:
    return ChangeSet(
        change_set_id=change_set_id or f"change-{patch.patch_id}",
        entity_id=patch.entity_id,
        asset_id=patch.asset_id,
        from_version_id=patch.from_version_id,
        to_version_id=patch.to_version_id,
        from_content_sha256=sha256_text(patch.from_content),
        to_content_sha256=sha256_text(patch.to_content),
        patch_sha256=content_patch_sha256(patch),
        fact_ids=patch.fact_ids,
        summary=patch.summary,
    )


class ApprovalService:
    """人工审核台账。

    状态：pending → approved / rejected。批准返回的 version_hash 是后续
    发布的唯一凭据；补丁、事实或实体任一变化都会产生新哈希，需重新提交审核。
    """

    def __init__(self, *, allowed_approvers: frozenset[str] | None = None):
        self._allowed_approvers = allowed_approvers
        self._facts: dict[str, tuple[Fact, ...]] = {}
        self._reviews: dict[str, ReviewRecord] = {}
        self._by_version_hash: dict[str, str] = {}

    @staticmethod
    def _now(now: datetime | None) -> datetime:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None:
            raise ValueError("时间必须包含时区信息")
        return value

    @staticmethod
    def _validate_facts(change: ChangeSet, facts: Sequence[Fact], at: datetime) -> None:
        by_id = {fact.fact_id: fact for fact in facts}
        if len(by_id) != len(facts):
            raise ApprovalError("事实 ID 重复")
        for fact_id in change.fact_ids:
            fact = by_id.get(fact_id)
            if fact is None or fact.entity_id != change.entity_id:
                raise ApprovalError(f"缺失或跨实体事实 {fact_id}")
            if fact.review_status != "approved" or fact.visibility != "public":
                raise ApprovalError(f"事实未批准公开 {fact_id}")
            if ((fact.effective_from and at.date() < fact.effective_from)
                    or (fact.effective_to and at.date() > fact.effective_to)):
                raise ApprovalError(f"事实不在有效期内 {fact_id}")

    def _validate_patch_binding(
        self,
        change_set: ChangeSet,
        facts: Sequence[Fact],
        patch: ContentPatch,
    ) -> str:
        if change_set.entity_id != patch.entity_id:
            raise ApprovalError("change_set 与 patch 的实体不一致")
        if change_set.asset_id != patch.asset_id:
            raise ApprovalError("change_set 与 patch 的资产不一致")
        if (
            change_set.from_version_id != patch.from_version_id
            or change_set.to_version_id != patch.to_version_id
        ):
            raise ApprovalError("change_set 与 patch 的版本不一致")
        if change_set.patch_sha256 != content_patch_sha256(patch):
            raise ApprovalError("change_set 的补丁摘要与 patch 不一致")
        if change_set.from_content_sha256 != sha256_text(patch.from_content):
            raise ApprovalError("change_set 的前版本内容摘要不一致")
        if change_set.to_content_sha256 != sha256_text(patch.to_content):
            raise ApprovalError("change_set 的后版本内容摘要不一致")
        if change_set.fact_ids != patch.fact_ids:
            raise ApprovalError("变更单与补丁引用的事实不一致")
        known = {fact.fact_id for fact in facts}
        unknown = set(change_set.fact_ids) - known
        if unknown:
            raise ApprovalError(
                "补丁引用了未提供的事实：" + ", ".join(sorted(unknown))
            )
        return facts_sha256(facts)

    def submit_for_review(
        self,
        change_set: ChangeSet,
        facts: Sequence[Fact],
        patch: ContentPatch,
        *,
        submitted_by: str = "r3-flow",
        now: datetime | None = None,
    ) -> str:
        if not submitted_by.strip():
            raise ValueError("submitted_by 不能为空")
        facts_hash = self._validate_patch_binding(change_set, facts, patch)
        self._validate_facts(change_set, facts, self._now(now))
        review_id = "review-" + sha256_text(
            _canonical(
                {
                    "change_set_id": change_set.change_set_id,
                    "patch_sha256": change_set.patch_sha256,
                    "facts_sha256": facts_hash,
                }
            )
        )[:16]
        if review_id in self._reviews:
            return review_id
        self._facts[review_id] = tuple(facts)
        self._reviews[review_id] = ReviewRecord(
            review_id=review_id,
            change_set=change_set,
            facts_sha256=facts_hash,
            status=ReviewStatus.PENDING,
            submitted_by=submitted_by,
            submitted_at=self._now(now),
        )
        return review_id

    def review(self, review_id: str) -> ReviewRecord:
        try:
            return self._reviews[review_id]
        except KeyError:
            raise KeyError(f"未知审核单：{review_id}") from None

    def reviews(self) -> tuple[ReviewRecord, ...]:
        return tuple(self._reviews.values())

    def approve(
        self,
        review_id: str,
        approver: str,
        *,
        now: datetime | None = None,
        note: str = "",
    ) -> str:
        record = self.review(review_id)
        if record.status != ReviewStatus.PENDING:
            raise ReviewStateError(
                f"审核单 {review_id} 状态为 {record.status.value}，不能再次审批"
            )
        if not approver.strip():
            raise ValueError("approver 不能为空")
        if (
            self._allowed_approvers is not None
            and approver not in self._allowed_approvers
        ):
            raise ApprovalPermissionError(f"审批人无权限：{approver}")
        self._validate_facts(record.change_set, self._facts[review_id], self._now(now))
        version_hash = version_hash_for(
            entity_id=record.change_set.entity_id,
            facts_sha=record.facts_sha256,
            patch_sha=record.change_set.patch_sha256,
        )
        self._reviews[review_id] = record.model_copy(
            update={
                "status": ReviewStatus.APPROVED,
                "decided_by": approver,
                "decided_at": self._now(now),
                "decision_reason": note,
                "version_hash": version_hash,
            }
        )
        self._by_version_hash[version_hash] = review_id
        return version_hash

    def reject(
        self,
        review_id: str,
        reason: str,
        *,
        actor: str = "",
        now: datetime | None = None,
    ) -> None:
        record = self.review(review_id)
        if record.status != ReviewStatus.PENDING:
            raise ReviewStateError(
                f"审核单 {review_id} 状态为 {record.status.value}，不能退回"
            )
        if self._allowed_approvers is not None and actor not in self._allowed_approvers:
            raise ApprovalPermissionError("无审核退回权限")
        if not reason.strip():
            raise ValueError("退回原因不能为空")
        self._reviews[review_id] = record.model_copy(
            update={
                "status": ReviewStatus.REJECTED,
                "decided_by": actor or record.submitted_by,
                "decided_at": self._now(now),
                "decision_reason": reason,
            }
        )

    def is_version_approved(self, version_hash: str) -> bool:
        try:
            self.assert_version_approved(version_hash)
        except ApprovalError:
            return False
        return True

    def review_for_version(self, version_hash: str) -> ReviewRecord | None:
        review_id = self._by_version_hash.get(version_hash)
        return self._reviews.get(review_id) if review_id else None

    def assert_version_approved(self, version_hash: str, *, now: datetime | None = None) -> ReviewRecord:
        record = self.review_for_version(version_hash)
        if record is None:
            raise VersionNotApprovedError(
                f"版本哈希没有已批准审核单：{version_hash[:16]}..."
            )
        self._validate_facts(record.change_set, self._facts[record.review_id], self._now(now))
        return record
