"""R3 模拟发布、生效检查与回滚（确定性服务）。

只做本地沙盒的工程闭环：把已批准 version_hash 的候选「发布」到一个本地
指针，执行模拟生效检查，必要时回滚。**不声明公网生效。**
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Callable

from pydantic import Field, model_validator

from geo_platform.core import ContractModel

from .approval import ApprovalService, ApprovalError


class ReleaseError(RuntimeError):
    """发布或回滚的流程错误。"""


class ReleasePermissionError(ReleaseError):
    """发布人无权限。"""


class ReleaseStateError(ReleaseError):
    """发布单状态不允许该操作。"""


class ReleaseNotApprovedError(ReleaseError):
    """没有对应已批准审核单的版本不能发布。"""


class ReleaseNotVerifiedError(ReleaseError):
    """未通过生效检查的发布不能进入复测。"""


class ReleaseStatus(str, Enum):
    PUBLISHED = "published"
    LIVE_VERIFIED = "live_verified"
    ROLLED_BACK = "rolled_back"


class ReleaseRecord(ContractModel):
    release_id: str = Field(min_length=1)
    version_hash: str = Field(min_length=1)
    publisher: str = Field(min_length=1)
    published_at: datetime
    previous_version_hash: str | None = None
    status: ReleaseStatus
    verified_at: datetime | None = None
    verification_note: str = ""
    rollback_at: datetime | None = None
    rollback_to_version_hash: str | None = None
    rollback_reason: str = ""

    @model_validator(mode="after")
    def _validate_state(self) -> "ReleaseRecord":
        if self.status == ReleaseStatus.LIVE_VERIFIED:
            if self.verified_at is None:
                raise ValueError("live_verified 必须有 verified_at")
        if self.status == ReleaseStatus.ROLLED_BACK:
            if self.rollback_at is None or not self.rollback_to_version_hash:
                raise ValueError("rolled_back 必须有回滚时间和目标哈希")
        return self


class ReleaseService:
    """本地模拟发布台账。

    - publish 只接受 ApprovalService 已批准的 version_hash；无权限发布被拒。
    - verify_live 是模拟生效检查（本地沙盒指针与版本一致）→ live_verified。
    - 只有 live_verified 的发布才可进入复测；回滚后回到未核实。
    - rollback 把当前指针恢复到指定版本哈希并记录。
    """

    def __init__(
        self,
        *,
        approvals: ApprovalService,
        allowed_publishers: frozenset[str] | None = None,
        live_probe: Callable[[str], bool] | None = None,
    ):
        self._approvals = approvals
        self._allowed_publishers = allowed_publishers
        self._live_probe = live_probe
        self._releases: dict[str, ReleaseRecord] = {}
        self._current_version_hash: str | None = None
        self._counter = 0

    @staticmethod
    def _now(now: datetime | None) -> datetime:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None:
            raise ValueError("时间必须包含时区信息")
        return value

    @property
    def current_version_hash(self) -> str | None:
        return self._current_version_hash

    def release(self, release_id: str) -> ReleaseRecord:
        try:
            return self._releases[release_id]
        except KeyError:
            raise KeyError(f"未知发布单：{release_id}") from None

    def releases(self) -> tuple[ReleaseRecord, ...]:
        return tuple(self._releases.values())

    def publish(
        self,
        version_hash: str,
        publisher: str,
        *,
        now: datetime | None = None,
        previous_version_hash: str | None = None,
        note: str = "",
    ) -> str:
        if not publisher.strip():
            raise ValueError("publisher 不能为空")
        if (
            self._allowed_publishers is not None
            and publisher not in self._allowed_publishers
        ):
            raise ReleasePermissionError(f"发布人无权限：{publisher}")
        try:
            self._approvals.assert_version_approved(version_hash)
        except ApprovalError as exc:
            raise ReleaseNotApprovedError(str(exc)) from exc
        self._counter += 1
        release_id = f"release-{self._counter:03d}"
        record = ReleaseRecord(
            release_id=release_id,
            version_hash=version_hash,
            publisher=publisher,
            published_at=self._now(now),
            previous_version_hash=(
                previous_version_hash
                if previous_version_hash is not None
                else self._current_version_hash
            ),
            status=ReleaseStatus.PUBLISHED,
        )
        self._releases[release_id] = record
        self._current_version_hash = version_hash
        return release_id

    def verify_live(
        self, release_id: str, *, now: datetime | None = None
    ) -> bool:
        record = self.release(release_id)
        if record.status == ReleaseStatus.ROLLED_BACK:
            return False
        if record.status == ReleaseStatus.LIVE_VERIFIED:
            return True
        ok = self._current_version_hash == record.version_hash
        if ok and self._live_probe is not None:
            ok = bool(self._live_probe(record.version_hash))
        if not ok:
            return False
        self._releases[release_id] = record.model_copy(
            update={
                "status": ReleaseStatus.LIVE_VERIFIED,
                "verified_at": self._now(now),
                "verification_note": "模拟生效检查通过（本地沙盒）；不声明公网生效",
            }
        )
        return True

    def rollback(
        self,
        release_id: str,
        to_version_hash: str,
        *,
        actor: str = "",
        now: datetime | None = None,
        reason: str = "",
    ) -> None:
        record = self.release(release_id)
        if record.status != ReleaseStatus.LIVE_VERIFIED:
            raise ReleaseStateError(
                f"发布单 {release_id} 当前状态为 {record.status.value}，不能回滚"
            )
        if not to_version_hash.strip():
            raise ValueError("回滚目标版本哈希不能为空")
        if to_version_hash == record.version_hash:
            raise ReleaseStateError("回滚目标不能等于当前版本")
        self._releases[release_id] = record.model_copy(
            update={
                "status": ReleaseStatus.ROLLED_BACK,
                "rollback_at": self._now(now),
                "rollback_to_version_hash": to_version_hash,
                "rollback_reason": reason or (f"{actor} 回滚" if actor else "回滚"),
            }
        )
        self._current_version_hash = to_version_hash

    def may_start_retest(self, release_id: str) -> bool:
        return self.release(release_id).status == ReleaseStatus.LIVE_VERIFIED

    def assert_retest_allowed(self, release_id: str) -> None:
        if not self.may_start_retest(release_id):
            raise ReleaseNotVerifiedError(
                f"发布单 {release_id} 尚未通过生效检查，不能进入复测"
            )
