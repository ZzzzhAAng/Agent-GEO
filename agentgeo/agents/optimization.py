"""内容生成角色，按冻结行动和工具权限装配编辑器。"""
from __future__ import annotations

from agentgeo.core.protocols import ENTITY_EDIT_TOOLS, LOCAL_EDIT_TOOLS
from agentgeo.optimization.execution.edit_asset import ExcerptGenerator, local_generator
from agentgeo.optimization.execution.executor import EntityActionExecutor

from .adapters.patch_generator import ModelEditor, ModelPatchGenerator, OptimizationAttempt, SYSTEM_PROMPT

__all__ = ["OptimizationAgent", "OptimizationAttempt", "SYSTEM_PROMPT"]


class OptimizationAgent(ModelEditor):
    async def generate_entity(self, *, task, plan, allowed_tools, revisions=None):
        actions = {action.action_type.value for action in plan.actions}
        if not actions <= allowed_tools or not actions <= {a.value for a in task.allowed_actions}:
            raise PermissionError("计划包含未授权行动")
        grants = allowed_tools & ENTITY_EDIT_TOOLS
        if task.allowed_edit_tools is not None:
            grants = grants.intersection(task.allowed_edit_tools)
        generators = {}
        for action in plan.actions:
            if action.action_type != "edit_existing_asset":
                continue
            tool = action.edit_tool
            if tool is None and len(grants) == 1:
                tool, = grants  # 旧计划只允许唯一的冻结工具。
            if tool not in grants:
                raise PermissionError("行动未固定一个获授权的执行工具")
            if action.excerpts:
                generator = ExcerptGenerator()
            elif tool in LOCAL_EDIT_TOOLS:
                generator = local_generator(tool)
            else:
                if self._model is None:
                    raise ValueError("所选编辑工具需要模型")
                generator = ModelPatchGenerator(
                    self._model, allowed_tools=frozenset({tool}), tool_executor=self._tool_executor,
                    budget=self._budget, revisions=revisions,
                )
            generators[action.action_id] = generator
        executor = EntityActionExecutor(action_generators=generators, budget=self._budget)
        return await executor.execute(task=task, plan=plan)
