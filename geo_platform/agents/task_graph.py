"""M4 简化任务图与执行器（总纲第 3.4 节的最小实现）。

主 Agent 输出经 Pydantic 校验的任务图，子 Agent 按权限取数。M4 先实现
最小子集：三种任务（诊断 / 内容生成 / 核验）、按引用名传递的上下文、
留出题权限标记，以及用共享 BudgetTracker 前后快照记录的每任务用量。
M5.1 增加策略规划任务（STRATEGY_PLANNING）；M5.2 增加决策任务（DECISION）。

尚未实现（M5–M6）：DAG 依赖解析和并发调度。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from geo_platform.core import ContentVersion
from geo_platform.llm import BudgetTracker

from .decision_agent import DecisionAgent
from .diagnosis_agent import DiagnosisAgent
from .optimization_agent import OptimizationAgent
from .strategy_planning_agent import StrategyPlanningAgent
from .verification_agent import VerificationAgent


class AgentType(str, Enum):
    STRATEGY_PLANNING = "strategy_planning"
    DIAGNOSIS = "diagnosis"
    OPTIMIZATION = "optimization"
    VERIFICATION = "verification"
    DECISION = "decision"


class TaskStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"
    REJECTED = "rejected"
    BUDGET_EXCEEDED = "budget_exceeded"


class ContextPermissionError(PermissionError):
    """任务无权读取标记为留出题的上下文数据。"""


@dataclass(frozen=True)
class TaskBudget:
    """单个任务的调用上限；shared BudgetTracker 仍然是总闸。"""

    max_model_calls: int = 4
    max_tokens: int = 40_000

    def __post_init__(self) -> None:
        if self.max_model_calls < 1:
            raise ValueError("max_model_calls 必须至少为 1")
        if self.max_tokens < 1:
            raise ValueError("max_tokens 必须至少为 1")


@dataclass(frozen=True)
class TaskUsage:
    model_calls: int = 0
    tokens: int = 0
    cost_cny: Decimal = Decimal("0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_calls": self.model_calls,
            "tokens": self.tokens,
            "cost_cny": format(self.cost_cny, "f"),
        }


@dataclass(frozen=True)
class AgentTask:
    """单个 Agent 任务；字段与总纲第 3.4 节一致。"""

    task_id: str
    agent: AgentType
    input_refs: tuple[str, ...]
    allowed_tools: frozenset[str] = frozenset()
    budget: TaskBudget | None = None
    deadline: datetime | None = None
    project_id: str = ""
    run_id: str = ""
    schema_version: str = "m4-task-v1"
    can_access_holdout: bool = False

    def __post_init__(self) -> None:
        if not self.task_id.strip():
            raise ValueError("task_id 不能为空")
        if not self.input_refs:
            raise ValueError("任务必须声明 input_refs")
        if len(set(self.input_refs)) != len(self.input_refs):
            raise ValueError("input_refs 不能重复")
        if self.deadline is not None and self.deadline.tzinfo is None:
            raise ValueError("deadline 必须包含时区信息")


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    agent: AgentType
    status: TaskStatus
    output_refs: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    error: str = ""
    usage: TaskUsage = TaskUsage()
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent": self.agent.value,
            "status": self.status.value,
            "output_refs": list(self.output_refs),
            "warnings": list(self.warnings),
            "error": self.error,
            "usage": self.usage.to_dict(),
            "started_at": (
                self.started_at.isoformat() if self.started_at else None
            ),
            "finished_at": (
                self.finished_at.isoformat() if self.finished_at else None
            ),
        }


@dataclass(frozen=True)
class _ContextEntry:
    value: Any
    holdout: bool = False


class ExecutionContext:
    """按引用名存取的任务输入输出；留出题数据必须显式标记。"""

    def __init__(self) -> None:
        self._entries: dict[str, _ContextEntry] = {}

    def put(self, ref: str, value: Any, *, holdout: bool = False) -> None:
        if not ref.strip():
            raise ValueError("引用名不能为空")
        self._entries[ref] = _ContextEntry(value=value, holdout=holdout)

    def get(self, ref: str, *, allow_holdout: bool = False) -> Any:
        try:
            entry = self._entries[ref]
        except KeyError:
            raise KeyError(f"上下文引用不存在：{ref}") from None
        if entry.holdout and not allow_holdout:
            raise ContextPermissionError(
                f"任务无权读取留出题上下文引用：{ref}"
            )
        return entry.value

    def has(self, ref: str) -> bool:
        return ref in self._entries

    def refs(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def is_holdout(self, ref: str) -> bool:
        return self._entries[ref].holdout


class SimpleTaskExecutor:
    """M4 阶段的简化任务执行器。

    上下文引用约定（按任务类型）：
      策略规划：hypotheses, approved_facts, strategy_constraints[, assets]
      决策：decision_input
      诊断：query, target, evidence, approved_facts
      内容生成：query, target, approved_facts, action_plan
      核验：query, target, approved_facts, attempt

    成功后的输出引用：
      策略规划 → strategy_plan；决策 → decision_result
      诊断 → diagnosis；内容生成 → attempt；
      核验 → verification 与 candidate（候选 ContentVersion）。
    """

    def __init__(
        self,
        *,
        diagnosis: DiagnosisAgent,
        optimization: OptimizationAgent,
        verification: VerificationAgent,
        budget: BudgetTracker,
        context: ExecutionContext | None = None,
        strategy_planning: StrategyPlanningAgent | None = None,
        decision: DecisionAgent | None = None,
    ):
        self._strategy_planning = strategy_planning
        self._decision = decision
        self._diagnosis = diagnosis
        self._optimization = optimization
        self._verification = verification
        self._budget = budget
        self._context = context or ExecutionContext()

    @property
    def context(self) -> ExecutionContext:
        return self._context

    async def execute_task(self, task: AgentTask) -> TaskResult:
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
        if (
            before.max_model_calls - before.model_calls_used <= 0
            or before.max_tokens - before.tokens_used <= 0
        ):
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.REJECTED,
                error="共享预算已用尽",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        try:
            inputs = {
                ref: self._context.get(
                    ref, allow_holdout=task.can_access_holdout
                )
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

        try:
            outputs = await self._run(task, inputs)
        except Exception as exc:  # noqa: BLE001 - 记录为任务失败，不吞掉上下文
            usage = self._usage(before)
            return TaskResult(
                task_id=task.task_id,
                agent=task.agent,
                status=TaskStatus.FAILED,
                error=f"{type(exc).__name__}: {exc}",
                usage=usage,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )

        for ref, value in outputs.items():
            self._context.put(ref, value)

        usage = self._usage(before)
        warnings: list[str] = []
        status = TaskStatus.SUCCESS
        if task.budget is not None and (
            usage.model_calls > task.budget.max_model_calls
            or usage.tokens > task.budget.max_tokens
        ):
            status = TaskStatus.BUDGET_EXCEEDED
            warnings.append(
                f"任务用量超出声明预算：{usage.model_calls} 次调用 / "
                f"{usage.tokens} Token"
            )
        return TaskResult(
            task_id=task.task_id,
            agent=task.agent,
            status=status,
            output_refs=tuple(outputs),
            warnings=tuple(warnings),
            usage=usage,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
        )

    async def _run(
        self, task: AgentTask, inputs: dict[str, Any]
    ) -> dict[str, Any]:
        if task.agent == AgentType.STRATEGY_PLANNING:
            if self._strategy_planning is None:
                raise RuntimeError("未配置策略规划 Agent")
            plan = await self._strategy_planning.plan(
                hypotheses=inputs["hypotheses"],
                approved_facts=inputs["approved_facts"],
                constraints=inputs["strategy_constraints"],
                allowed_tools=task.allowed_tools,
                assets=inputs.get("assets", ()),
                historical_performance=inputs.get("historical_performance"),
            )
            return {"strategy_plan": plan}

        if task.agent == AgentType.DECISION:
            if self._decision is None:
                raise RuntimeError("未配置决策 Agent")
            decision_result = await self._decision.decide(inputs["decision_input"])
            return {"decision_result": decision_result}

        if task.agent == AgentType.DIAGNOSIS:
            decision = await self._diagnosis.diagnose_from_evidence(
                query=inputs["query"],
                target=inputs["target"],
                evidence=inputs["evidence"],
                approved_facts=inputs["approved_facts"],
                allowed_tools=task.allowed_tools,
            )
            return {"diagnosis": decision}

        if task.agent == AgentType.OPTIMIZATION:
            attempt = await self._optimization.generate_from_plan(
                action_plan=inputs["action_plan"],
                query=inputs["query"],
                current_version=inputs["target"],
                approved_facts=inputs["approved_facts"],
            )
            return {"attempt": attempt}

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
        verification = await self._verification.verify(
            query=inputs["query"],
            original=original,
            candidate_html=attempt.candidate_html,
            tool_decision=attempt.decision,
            approved_facts=inputs["approved_facts"],
            key_changes=attempt.key_changes,
        )
        return {"verification": verification, "candidate": candidate}

    def _usage(self, before) -> TaskUsage:
        after = self._budget.snapshot()
        return TaskUsage(
            model_calls=after.model_calls_used - before.model_calls_used,
            tokens=after.tokens_used - before.tokens_used,
            cost_cny=after.cost_used_cny - before.cost_used_cny,
        )
