"""单步执行的上下文、预算、时限和结果隔离，兼容旧任务图。"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from agentgeo.llm import BudgetExceeded, BudgetTracker

from .context import (
    AgentTask, AgentType, ContextPermissionError, ExecutionContext, TaskResult, TaskStatus, TaskUsage,
)

if TYPE_CHECKING:
    from agentgeo.agents import (
        DecisionAgent, DiagnosisAgent, OptimizationAgent, StrategyPlanningAgent, VerificationAgent,
    )


class SimpleTaskExecutor:
    """按上下文范围串行执行角色，成功后一次性写入产物引用。"""

    def __init__(
        self,
        *,
        diagnosis: DiagnosisAgent | None,
        optimization: OptimizationAgent | None,
        verification: VerificationAgent | None,
        budget: BudgetTracker,
        context: ExecutionContext | None = None,
        strategy_planning: StrategyPlanningAgent | None = None,
        decision: DecisionAgent | None = None,
    ):
        self._agents = {
            AgentType.DIAGNOSIS: diagnosis,
            AgentType.STRATEGY_PLANNING: strategy_planning,
            AgentType.OPTIMIZATION: optimization,
            AgentType.VERIFICATION: verification,
            AgentType.DECISION: decision,
        }
        self._budget = budget
        self._context = context or ExecutionContext()
        self._serial = asyncio.Lock()

    @property
    def context(self) -> ExecutionContext:
        return self._context

    async def execute_task(self, task: AgentTask) -> TaskResult:
        async with self._serial:
            return await self._execute(task)

    async def _execute(self, task: AgentTask) -> TaskResult:
        started_at = datetime.now(timezone.utc)
        before = self._budget.snapshot()
        if task.deadline is not None and task.deadline <= started_at:
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.REJECTED,
                error="任务已过截止时间",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )
        # 等于上限时允许零调用的本地任务。任何新请求仍须经 reserve_model_call。
        if before.model_calls_used > before.max_model_calls or before.tokens_used > before.max_tokens:
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.REJECTED,
                error="共享预算已超额",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        try:
            if (task.project_id, task.run_id, task.entity_id) != self._context.scope:
                raise ContextPermissionError("上下文不属于当前项目、轮次或实体")
            if task.schema_version == "entity-v1" and not task.entity_id:
                raise ContextPermissionError("实体任务缺少目标实体")
            prefix = (
                f"{task.project_id}/{task.run_id}/{task.task_id}/{task.attempt}/"
                if task.run_id else ""
            )
            if prefix and any(key.startswith(prefix) for key in self._context.refs()):
                raise ContextPermissionError("该轮任务已完成，不能重复调用")
            allow = (
                not task.entity_id and task.can_access_holdout
                and task.agent in {AgentType.VERIFICATION, AgentType.DECISION}
            )
            inputs = {
                ref: self._context.get(ref, allow_holdout=allow)
                for ref in task.input_refs
            }
        except ContextPermissionError as exc:
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.REJECTED,
                error=str(exc),
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )
        except KeyError as exc:
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.FAILED,
                error=str(exc),
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        cap = task.budget
        limits = self._budget.task_limits(cap.max_model_calls, cap.max_tokens) if cap else nullcontext()
        try:
            with limits:
                if task.deadline:
                    seconds = (task.deadline - datetime.now(timezone.utc)).total_seconds()
                    outputs = await asyncio.wait_for(self._run(task, inputs), seconds)
                    if datetime.now(timezone.utc) > task.deadline:
                        raise TimeoutError("任务超过截止时间")
                else:
                    outputs = await self._run(task, inputs)
            usage = self._usage(before)
            after = self._budget.snapshot()
            if self._budget.requires_reconciliation:
                raise RuntimeError("存在计费不明的模型调用，请人工核账")
            if (
                (cap and (usage.model_calls > cap.max_model_calls or usage.tokens > cap.max_tokens))
                or after.tokens_used > after.max_tokens
                or (after.max_cost_cny is not None and after.cost_used_cny > after.max_cost_cny)
            ):
                return TaskResult(
                    task_id=task.task_id, agent=task.agent, status=TaskStatus.BUDGET_EXCEEDED,
                    usage=usage, warnings=("用量超限，产物隔离",),
                    started_at=started_at, finished_at=datetime.now(timezone.utc),
                )
            if any(self._context.has(prefix + key) for key in outputs):
                raise ContextPermissionError("不能覆盖已完成的任务产物")
            restricted = any(self._context.is_holdout(ref) for ref in task.input_refs)
            for key, value in outputs.items():
                self._context.put(prefix + key, value, holdout=restricted)
            return TaskResult(
                task_id=task.task_id, agent=task.agent, status=TaskStatus.SUCCESS,
                output_refs=tuple(prefix + key for key in outputs), usage=usage,
                started_at=started_at, finished_at=datetime.now(timezone.utc),
            )
        except Exception as exc:
            status = TaskStatus.FAILED
            if isinstance(exc, BudgetExceeded) and not self._budget.requires_reconciliation:
                status = TaskStatus.BUDGET_EXCEEDED
            elif isinstance(exc, (PermissionError, TimeoutError)):
                status = TaskStatus.REJECTED
            return TaskResult(
                task_id=task.task_id, agent=task.agent, status=status,
                error=f"{type(exc).__name__}: {exc}", usage=self._usage(before),
                started_at=started_at, finished_at=datetime.now(timezone.utc),
            )

    async def _run(self, task: AgentTask, inputs: dict[str, Any]) -> dict[str, Any]:
        agent = self._agents[task.agent]
        if task.agent == AgentType.DECISION:
            if agent is None:
                raise RuntimeError("未配置决策 Agent")
            return {"decision_result": await agent.decide(inputs["decision_input"])}
        if task.entity_id:
            from .entity_dispatch import run_entity_task

            return await run_entity_task(task, inputs, agent)

        from .page_dispatch import run_page_task

        return await run_page_task(task, inputs, agent)

    def _usage(self, before) -> TaskUsage:
        after = self._budget.snapshot()
        return TaskUsage(
            rounds=after.rounds_used - before.rounds_used,
            tool_calls=after.tool_calls_used - before.tool_calls_used,
            model_calls=after.model_calls_used - before.model_calls_used,
            tokens=after.tokens_used - before.tokens_used,
            cost_cny=after.cost_used_cny - before.cost_used_cny,
        )
