"""按需导入单页模型工具。预处理独立注册。"""
from agentgeo import _compat_exports

from .registry import registry

__all__ = ["registry", "optimize_bluf", "optimize_structure", "inject_entities"]

__getattr__ = _compat_exports({
    "optimize_bluf": "agentgeo.tools.BlufOptimization.optimize_bluf",
    "optimize_structure": "agentgeo.tools.StructureOptimization.optimize_structure",
    "inject_entities": "agentgeo.tools.EntityInjection.inject_entities",
    "isolate_noise": "agentgeo.tools.NoiseIsolator.isolate_noise",
})


def __dir__():
    return sorted(set(globals()) | set(__all__))
