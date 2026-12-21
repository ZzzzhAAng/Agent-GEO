"""资产修改准入检查，供后续执行器和发布流程复用。"""
from __future__ import annotations

from .contracts import (
    EntityAction,
    EntityOptimizationTask,
    InformationAsset,
)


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
    if not asset.editable:
        raise AssetModificationDenied(asset_id, "资产为只读或第三方来源")
    if asset_id not in task.authorized_asset_ids:
        raise AssetModificationDenied(asset_id, "资产未列入显式授权范围")
    return asset
