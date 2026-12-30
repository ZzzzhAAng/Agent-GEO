"""读取、引用、编辑、模型处理及发布授权。"""
from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from pydantic import StrictBool, field_validator

from agentgeo.core import ContractModel, FactVisibility

if TYPE_CHECKING:
    from .assets import InformationAsset
    from .snapshot import KnowledgeSnapshot
    from .task import EntityOptimizationTask


class EntityAction(str, Enum):
    COLLECT_EVIDENCE = "collect_evidence"
    EDIT_EXISTING_ASSET = "edit_existing_asset"
    CREATE_ASSET = "create_asset"
    EXTERNAL_CORRECTION = "external_correction"
    OBSERVE = "observe"


class AssetControl(str, Enum):
    OWNED_EDITABLE = "owned_editable"
    OWNED_READ_ONLY = "owned_read_only"
    EXTERNAL_READ_ONLY = "external_read_only"


class AssetPermissions(ContractModel):
    """显式策略默认拒绝。编辑仍由资产控制权和任务授权共同决定。"""

    read: StrictBool = False
    use_as_evidence: StrictBool = False
    model_ids: tuple[str, ...] = ()
    publish: StrictBool = False

    @field_validator("model_ids")
    @classmethod
    def _exact_models(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values) or any(not v.strip() or "*" in v for v in values):
            raise ValueError("模型授权必须逐个填写唯一的模型标识")
        return values


class AssetAccess:
    """信息资产的访问判定，兼容历史数据缺省策略。"""

    if TYPE_CHECKING:
        permissions: AssetPermissions | None
        visibility: FactVisibility
        control: AssetControl

    @property
    def readable(self) -> bool:
        return self.permissions is None or self.permissions.read

    @property
    def public_readable(self) -> bool:
        return self.readable and self.visibility == FactVisibility.PUBLIC

    @property
    def public_evidence(self) -> bool:
        return self.public_readable and (self.permissions is None or self.permissions.use_as_evidence)

    @property
    def publishable(self) -> bool:
        return self.public_readable and (self.permissions is None or self.permissions.publish)

    def allows_public_model(self, model_id: str | None) -> bool:
        return self.public_readable and (
            self.permissions is None or model_id in self.permissions.model_ids
        )

    @property
    def editable(self) -> bool:
        return self.control == AssetControl.OWNED_EDITABLE


class AssetModificationDenied(PermissionError):
    def __init__(self, asset_id: str, reason: str):
        super().__init__(f"无权修改资产 {asset_id}：{reason}")
        self.asset_id = asset_id
        self.reason = reason


def require_editable_asset(
    task: EntityOptimizationTask, asset_id: str
) -> InformationAsset:
    """执行前再次确认动作许可、资产编辑权与显式授权范围。"""
    try:
        asset = task.snapshot.asset(asset_id)
    except KeyError as exc:
        raise AssetModificationDenied(asset_id, "资产不在冻结快照中") from exc
    if EntityAction.EDIT_EXISTING_ASSET not in task.allowed_actions:
        raise AssetModificationDenied(asset_id, "任务未允许修改现有资产")
    if not asset.public_readable:
        raise AssetModificationDenied(asset_id, "内部或不可读资产不能参与公开优化")
    if not asset.editable:
        raise AssetModificationDenied(asset_id, "资产为只读或第三方来源")
    if asset_id not in task.authorized_asset_ids:
        raise AssetModificationDenied(asset_id, "资产未列入显式授权范围")
    return asset


def controlled_model_content(
    asset: InformationAsset, *, model_id: str, controlled_model_ids: frozenset[str],
) -> str:
    """仅供独立内部流程显式取用。受控模型名单由运行环境提供，不从任务读入。"""
    policy = asset.permissions
    if (asset.visibility != FactVisibility.INTERNAL or not asset.readable or policy is None
            or model_id not in controlled_model_ids or model_id not in policy.model_ids):
        raise PermissionError("内部资料未授权该受控模型处理")
    return asset.active_version.content


def model_task_view(
    task: EntityOptimizationTask, *, model_id: str | None,
    snapshot: KnowledgeSnapshot | None = None,
    asset_ids: set[str] | None = None, fact_ids: set[str] | None = None,
) -> EntityOptimizationTask:
    """只给外部处理器当前公开版本和获准事实。此视图不能用于存档、签批或指纹计算。"""
    source = snapshot or task.snapshot
    public = {f.fact_id for f in source.approved_public_facts(as_of=task.as_of)}
    records = tuple(
        record for record in source.current_fact_records()
        if record.fact.fact_id in public
        and all(a.allows_public_model(model_id) for a in source.evidence_assets(record))
    )
    permitted = {r.fact.fact_id for r in records}
    if fact_ids is not None:
        records = tuple(r for r in records if r.fact.fact_id in fact_ids)
    visible_facts = {r.fact.fact_id for r in records}
    assets = tuple(
        a.model_copy(update={
            "versions": (a.active_version,),
            "fact_ids": tuple(key for key in a.fact_ids if key in visible_facts),
        })
        for a in source.assets
        if (asset_ids is None or a.asset_id in asset_ids)
        and a.allows_public_model(model_id) and set(a.fact_ids) <= permitted
    )
    visible_ids = {a.asset_id for a in assets}
    visible_versions = {a.active_version_id for a in assets}
    # 视图只保留每条获准事实的单个当前修订。来源版本没有提供时只保留已核准摘录，
    # 不暴露历史正文，也不留下指向不存在版本的链接。原始修订号及证据链始终保存在本地。
    projected = []
    for record in records:
        evidence = record.evidence
        if evidence.asset_version_id is not None and evidence.asset_version_id not in visible_versions:
            evidence = evidence.model_copy(update={"asset_id": None, "asset_version_id": None})
        projected.append(record.model_copy(update={
            "revision": 1, "supersedes_revision": None, "evidence": evidence,
        }))
    return task.model_copy(update={
        "snapshot": source.model_copy(update={"assets": assets, "facts": tuple(projected)}),
        "authorized_asset_ids": tuple(k for k in task.authorized_asset_ids if k in visible_ids),
    })
