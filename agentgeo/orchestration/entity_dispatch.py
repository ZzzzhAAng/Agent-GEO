"""实体派发只使用本轮开发任务及获准的事实和行动。"""
from __future__ import annotations

from typing import Any

from .context import AgentTask, AgentType, ContextPermissionError


async def run_entity_task(task: AgentTask, inputs: dict[str, Any], agent) -> dict[str, Any]:
    if not task.entity_id:
        raise ContextPermissionError("实体任务缺少目标实体")
    entity = inputs["entity_task"]
    approved = {f.fact_id for f in entity.facts_for_generation() if f.entity_id == task.entity_id}
    if task.agent == AgentType.DIAGNOSIS:
        if any(set(ids) - approved for ids in inputs["fact_ids"].values()):
            raise ContextPermissionError("诊断请求超出本轮实体事实范围")
        return {"diagnoses": agent.diagnose_entity(
            task=entity, answers=inputs["answers"], relevant_fact_ids=inputs["fact_ids"],
            target_entity_id=task.entity_id, measurement_mode=inputs.get("measurement_mode", "sandbox"),
        )}
    if task.agent == AgentType.STRATEGY_PLANNING:
        return {"plan": await agent.plan_entity(
            task=entity, diagnoses=inputs["diagnoses"], edit_tool=inputs.get("edit_tool"),
            allowed_edit_tools=inputs.get("allowed_edit_tools"), entity_metrics=inputs.get("entity_metrics", ()),
        )}
    if task.agent == AgentType.OPTIMIZATION:
        if any(set(a.fact_ids) - approved for a in inputs["plan"].actions):
            raise ContextPermissionError("生成请求超出本轮实体事实范围")
        return {"execution": await agent.generate_entity(
            task=entity, plan=inputs["plan"], allowed_tools=task.allowed_tools,
            revisions=inputs.get("revisions"),
        )}
    if task.agent == AgentType.VERIFICATION:
        return {"verification": await agent.verify_entity(
            task=entity, execution=inputs["execution"],
        )}
    raise ValueError(f"不支持的实体派发角色 {task.agent}")
