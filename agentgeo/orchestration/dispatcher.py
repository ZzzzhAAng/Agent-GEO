"""装配企业任务的五个业务角色，收集单步用量和产物。"""
from __future__ import annotations

from typing import Mapping

from pydantic import TypeAdapter

from agentgeo import agents
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.measurement import DiagnosisResult
from agentgeo.projects import BudgetUsage, TaskDocument

from .context import (
    AgentTask,
    AgentType,
    ContextPermissionError,
    ExecutionContext,
    TaskBudget,
    TaskStatus,
    encode_json,
)
from .scope import EntityRunScope
from .task_executor import SimpleTaskExecutor


_DIAGNOSES = TypeAdapter(tuple[DiagnosisResult, ...])


def build_dispatch(
    *, doc: TaskDocument, scope: EntityRunScope, role: AgentType, inputs: dict, attempt: int,
    models: Mapping[AgentType, ChatModel], budget: BudgetTracker, tools: frozenset[str],
) -> tuple[SimpleTaskExecutor, AgentTask]:
    """每个任务使用新上下文。只有决策角色接收汇总输入，不添加开发或留出题。"""
    if scope != EntityRunScope.load(doc):
        raise ContextPermissionError("派发范围与冻结任务不一致")
    if "entity_task" in inputs or (role == AgentType.DECISION and set(inputs) != {"decision_input"}):
        raise ContextPermissionError("不能覆盖冻结任务或向决策角色传入额外数据")
    project_id = doc.task.plan.plan.project.project_id
    context = ExecutionContext(project_id=project_id, run_id=scope.run_id, entity_id=scope.entity_id)
    model = models.get(role)
    if role == AgentType.STRATEGY_PLANNING and (
        not budget.limits.max_model_calls or not budget.limits.max_tokens
    ):
        model = None  # 规则排序可独立完成。
    executor = SimpleTaskExecutor(
        context=context, budget=budget,
        diagnosis=agents.DiagnosisAgent(None, budget) if role == AgentType.DIAGNOSIS else None,
        strategy_planning=(
            agents.StrategyPlanningAgent(model, budget) if role == AgentType.STRATEGY_PLANNING else None
        ),
        optimization=agents.OptimizationAgent(model, budget) if role == AgentType.OPTIMIZATION else None,
        verification=agents.VerificationAgent(model, budget) if role == AgentType.VERIFICATION else None,
        decision=agents.DecisionAgent(model, budget) if role == AgentType.DECISION else None,
    )
    if role != AgentType.DECISION:
        inputs = {"entity_task": scope.task, **inputs}
    for key, value in inputs.items():
        context.put(key, value)
    job = AgentTask(
        task_id=f"{doc.task.task_id}-{role.value}", agent=role, input_refs=tuple(inputs),
        allowed_tools=frozenset(tools), attempt=attempt, deadline=scope.deadline,
        project_id=project_id, run_id=scope.run_id, entity_id=scope.entity_id,
        schema_version="entity-v1",
        budget=TaskBudget(max_model_calls=budget.limits.max_model_calls, max_tokens=budget.limits.max_tokens),
    )
    return executor, job


async def dispatch(executor: SimpleTaskExecutor, job: AgentTask):
    """收集派发状态、用量和隔离产物，不在这里推进项目状态。"""
    role = job.agent
    result = await executor.execute_task(job)
    usage = BudgetUsage(
        model_calls=result.usage.model_calls, unclassified_tokens=result.usage.tokens,
        rounds=result.usage.rounds, tool_calls=result.usage.tool_calls, cost_cny=result.usage.cost_cny,
    )
    details = {
        "project_id": job.project_id, "run_id": job.run_id, "entity_id": job.entity_id,
        "agent": role.value, "attempt": str(job.attempt), "schema_version": job.schema_version,
        "inputs": encode_json(job.input_refs), "tools": encode_json(sorted(job.allowed_tools)),
        "deadline": job.deadline.isoformat() if job.deadline else "",
        "budget": encode_json(vars(job.budget)), "result": encode_json(result.to_dict()),
    }
    step = {"usage": usage, "details": details}
    if result.status != TaskStatus.SUCCESS:
        return result.status, None, step
    ref, = result.output_refs
    value = executor.context.get(ref)
    if role == AgentType.DIAGNOSIS:
        raw = _DIAGNOSES.dump_json(value, round_trip=True).decode()
    else:
        raw = value.model_dump_json(round_trip=True) if value is not None else "null"
    step["artifacts"] = {ref: raw}
    return result.status, value, step
