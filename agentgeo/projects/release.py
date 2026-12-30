"""R3 模拟发布、生效检查与回滚（确定性服务）。

只做本地沙盒的工程闭环：把已批准 version_hash 的候选「发布」到一个本地
指针，执行模拟生效检查，必要时回滚。**不声明公网生效。**
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Callable

from pydantic import Field, model_validator

from agentgeo.core import ContractModel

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


class AssetFingerprint(ContractModel):
    version_id: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReleasedAsset(ContractModel):
    asset_id: str = Field(min_length=1)
    before: AssetFingerprint | None  # 新建资产的基版为空，撤回时恢复为不存在。
    after: AssetFingerprint

    @model_validator(mode="after")
    def _validate_change(self) -> "ReleasedAsset":
        if self.before and (self.before.version_id == self.after.version_id
                            or self.before.content_sha256 == self.after.content_sha256):
            raise ValueError("发布资产必须有新版本和实际正文变化")
        return self


class ReleaseRecord(ContractModel):
    release_id: str = Field(min_length=1)
    version_hash: str = Field(min_length=1)
    publisher: str = Field(min_length=1)
    published_at: datetime
    previous_version_hash: str | None = None
    task_id: str | None = None
    asset_changes: tuple[ReleasedAsset, ...] = ()
    status: ReleaseStatus
    verified_at: datetime | None = None
    verification_note: str = ""
    rollback_at: datetime | None = None
    rollback_to_version_hash: str | None = None
    rollback_reason: str = ""
    rollback_actor: str | None = None
    rollback_verified_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_state(self) -> "ReleaseRecord":
        if len({a.asset_id for a in self.asset_changes}) != len(self.asset_changes):
            raise ValueError("发布单不得重复登记同一资产")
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
        history: tuple[ReleaseRecord, ...] = (),
        initial_version_hash: str | None = None,
    ):
        self._approvals = approvals
        self._allowed_publishers = allowed_publishers
        self._live_probe = live_probe
        self._releases: dict[str, ReleaseRecord] = {}
        self._current_version_hash = history[0].previous_version_hash if history else initial_version_hash
        self._current_release_id: str | None = None
        self._counter = 0
        for record in history:
            if record.previous_version_hash != self._current_version_hash:
                raise ReleaseStateError("发布记录存在断开的版本链")
            self._counter += 1
            if record.release_id != f"release-{self._counter:03d}":
                raise ReleaseStateError("发布记录顺序错误")
            self._releases[record.release_id] = record
            reverted = record.status == ReleaseStatus.ROLLED_BACK
            self._current_release_id = None if reverted else record.release_id
            self._current_version_hash = record.rollback_to_version_hash if reverted else record.version_hash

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

    def assert_asset_base(self, supplied: dict[str, AssetFingerprint]) -> None:
        """回放所有已登记资产，防止后一次只改手册时丢失官网当前基版。"""
        current: dict[str, AssetFingerprint | None] = {}
        for record in self.releases():
            if not record.asset_changes:
                raise ReleaseStateError("历史发布单缺少资产指纹，须先核实生效基版")
            reverted = record.status == ReleaseStatus.ROLLED_BACK
            if (reverted and not record.rollback_verified_at) or record.status == ReleaseStatus.PUBLISHED:
                raise ReleaseStateError("发布或回滚尚未完成生效核实")
            for change in record.asset_changes:
                key = change.asset_id
                if key in current and current[key] != change.before:
                    raise ReleaseStateError(f"资产 {key} 的历史版本链不连续")
                current[key] = change.before if reverted else change.after
        for key, expected in current.items():
            if supplied.get(key) != expected:
                raise ReleaseStateError(f"资产 {key} 基版与当前生效版本不一致，须更新快照并重新审批")

    def publish(
        self,
        version_hash: str,
        publisher: str,
        *,
        now: datetime | None = None,
        previous_version_hash: str | None = None,
        note: str = "",
        task_id: str | None = None,
        asset_changes: tuple[ReleasedAsset, ...] = (),
    ) -> str:
        if not publisher.strip():
            raise ValueError("publisher 不能为空")
        if (
            self._allowed_publishers is not None
            and publisher not in self._allowed_publishers
        ):
            raise ReleasePermissionError(f"发布人无权限：{publisher}")
        try:
            self._approvals.assert_version_approved(version_hash, now=now)
        except ApprovalError as exc:
            raise ReleaseNotApprovedError(str(exc)) from exc
        if previous_version_hash is not None and previous_version_hash != self._current_version_hash:
            raise ReleaseStateError("发布基版与当前版本不一致")
        self._counter += 1
        release_id = f"release-{self._counter:03d}"
        record = ReleaseRecord(
            release_id=release_id,
            task_id=task_id,
            asset_changes=asset_changes,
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
        self._current_release_id = release_id
        self._current_version_hash = version_hash
        return release_id

    def verify_live(
        self, release_id: str, *, now: datetime | None = None
    ) -> bool:
        record = self.release(release_id)
        if release_id != self._current_release_id or record.status == ReleaseStatus.ROLLED_BACK:
            return False
        ok = self._current_version_hash == record.version_hash
        if ok and self._live_probe is not None:
            ok = bool(self._live_probe(record.version_hash))
        if not ok:
            self._releases[release_id] = record.model_copy(update={
                "status": ReleaseStatus.PUBLISHED, "verified_at": None, "verification_note": ""
            })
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
        if not actor.strip() or (
            self._allowed_publishers is not None and actor not in self._allowed_publishers
        ):
            raise ReleasePermissionError("无回滚权限")
        if not self.may_start_retest(release_id):
            raise ReleaseStateError(
                f"发布单 {release_id} 当前状态为 {record.status.value}，不能回滚"
            )
        if not to_version_hash or to_version_hash != record.previous_version_hash:
            raise ReleaseStateError("仅允许回滚到该发布单绑定的上一版本")
        if not to_version_hash.strip():
            raise ValueError("回滚目标版本哈希不能为空")
        if to_version_hash == record.version_hash:
            raise ReleaseStateError("回滚目标不能等于当前版本")
        self._releases[release_id] = record.model_copy(
            update={
                "status": ReleaseStatus.ROLLED_BACK,
                "rollback_at": self._now(now),
                "rollback_actor": actor,
                "rollback_to_version_hash": to_version_hash,
                "rollback_reason": reason or (f"{actor} 回滚" if actor else "回滚"),
            }
        )
        self._current_release_id = None
        self._current_version_hash = to_version_hash

    def verify_rollback(self, release_id: str, *, now: datetime | None = None) -> bool:
        record = self.release(release_id)
        if (record.status != ReleaseStatus.ROLLED_BACK
                or record.release_id != next(reversed(self._releases))
                or record.rollback_to_version_hash != self._current_version_hash):
            return False
        ok = self._live_probe is None or bool(self._live_probe(self._current_version_hash))
        self._releases[release_id] = record.model_copy(
            update={"rollback_verified_at": self._now(now) if ok else None}
        )
        return ok

    def may_start_retest(self, release_id: str) -> bool:
        record = self.release(release_id)
        return (
            release_id == self._current_release_id
            and self._current_version_hash == record.version_hash
            and record.status == ReleaseStatus.LIVE_VERIFIED
        )

    def assert_retest_allowed(self, release_id: str) -> None:
        if not self.may_start_retest(release_id):
            raise ReleaseNotVerifiedError(
                f"发布单 {release_id} 尚未通过生效检查，不能进入复测"
            )
