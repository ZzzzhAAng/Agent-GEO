"""旧任务图的单页适配器。仅在读取无实体 ID 的页面任务时加载。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from agentgeo.core import ContentVersion
from agentgeo.core.protocols import active_page_tools

from .context import AgentTask, AgentType, ContextPermissionError


async def run_page_task(task: AgentTask, inputs: dict[str, Any], agent) -> dict[str, Any]:
    if task.entity_id:
        raise ContextPermissionError("实体任务不能进入单页流程")
    if task.agent != AgentType.VERIFICATION:
        allowed_tools = active_page_tools(task.allowed_tools)
    if task.agent == AgentType.STRATEGY_PLANNING:
        if agent is None:
            raise RuntimeError("未配置策略规划 Agent")
        plan = await agent.plan(
            hypotheses=inputs["hypotheses"],
            approved_facts=inputs["approved_facts"],
            constraints=inputs["strategy_constraints"],
            allowed_tools=allowed_tools,
            assets=inputs.get("assets", ()),
            historical_performance=inputs.get("historical_performance"),
        )
        return {"strategy_plan": plan}

    if task.agent == AgentType.DIAGNOSIS:
        decision = await agent.diagnose_from_evidence(
            query=inputs["query"],
            target=inputs["target"],
            evidence=inputs["evidence"],
            approved_facts=inputs["approved_facts"],
            allowed_tools=allowed_tools,
        )
        return {"diagnosis": decision}

    if task.agent == AgentType.OPTIMIZATION:
        if inputs["action_plan"].selected_tool not in allowed_tools:
            raise ContextPermissionError("所选工具未获本任务授权")
        attempt = await agent.generate_from_plan(
            action_plan=inputs["action_plan"],
            query=inputs["query"],
            current_version=inputs["target"],
            approved_facts=inputs["approved_facts"],
        )
        return {"attempt": attempt}

    if task.agent != AgentType.VERIFICATION:
        raise ValueError(f"不支持的单页派发角色 {task.agent}")
    original: ContentVersion = inputs["target"]
    attempt = inputs["attempt"]
    candidate = ContentVersion.create(
        version_id=f"{original.version_id}:{task.task_id}:candidate",
        entity_id=original.entity_id,
        version_number=original.version_number + 1,
        parent_version_id=original.version_id,
        html=attempt.candidate_html,
        created_at=datetime.now(timezone.utc),
    )
    verification = await agent.verify(
        query=inputs["query"],
        original=original,
        candidate_html=attempt.candidate_html,
        tool_decision=attempt.decision,
        approved_facts=inputs["approved_facts"],
        key_changes=attempt.key_changes,
    )
    return {"verification": verification, "candidate": candidate}
