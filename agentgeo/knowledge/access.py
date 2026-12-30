"""兼容旧导入。实现见下列模块。"""
from .permissions import (
    AssetModificationDenied,
    require_editable_asset,
    controlled_model_content,
    model_task_view,
)

__all__ = [
    "AssetModificationDenied",
    "require_editable_asset",
    "controlled_model_content",
    "model_task_view",
]
