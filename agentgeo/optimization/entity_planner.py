"""兼容旧导入。实现见下列模块。"""
from agentgeo.optimization.planning.budget import DEFAULT_ACTION_BUDGETS
from agentgeo.optimization.planning.planner import EntityOptimizationPlanner

__all__ = [
    "DEFAULT_ACTION_BUDGETS",
    "EntityOptimizationPlanner",
]
