"""候选和未发送工单的生成。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.optimization.execution.contracts": (
        "EntityExecutionResult", "PatchGenerator", "PatchProposal", "ResourceUsage",
    ),
    "agentgeo.optimization.execution.executor": ("EntityActionExecutor",),
})
