"""兼容旧导入。实现见下列模块。"""

from agentgeo import _compat_exports
from agentgeo.optimization.execution.contracts import PatchGenerator
from agentgeo.optimization.execution.edit_asset import ApprovedFactInsertionGenerator
from agentgeo.optimization.execution.executor import EntityActionExecutor

__all__ = [
    "PatchGenerator",
    "ApprovedFactInsertionGenerator",
    "ModelPatchGenerator",
    "EntityActionExecutor",
]


__getattr__ = _compat_exports({
    "ModelPatchGenerator": "agentgeo.agents.adapters.patch_generator.ModelPatchGenerator",
})
