"""任务标识、限额、产物引用和留出题隔离。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping

from agentgeo.core import sha256_text
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.projects import TaskDocument, TaskTransitionError

if TYPE_CHECKING:
    from .sandbox import Sandbox
    from .scope import EntityRunScope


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
        if self.max_model_calls < 0 or self.max_tokens < 0:
            raise ValueError("任务剩余额度不能为负数")


@dataclass(frozen=True)
class TaskUsage:
    model_calls: int = 0
    tokens: int = 0
    cost_cny: Decimal = Decimal("0")
    rounds: int = 0
    tool_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rounds": self.rounds, "tool_calls": self.tool_calls,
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
    entity_id: str = ""
    attempt: int = 1
    schema_version: str = "m4-task-v1"
    can_access_holdout: bool = False

    def __post_init__(self) -> None:
        if self.attempt < 1 or bool(self.project_id) != bool(self.run_id):
            raise ValueError("项目与运行必须成对提供，尝试号必须为正")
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

    def __init__(self, *, project_id: str = "", run_id: str = "", entity_id: str = "") -> None:
        self.scope = (project_id, run_id, entity_id)
        self._entries: dict[str, _ContextEntry] = {}

    def put(self, ref: str, value: Any, *, holdout: bool = False) -> None:
        if not ref.strip():
            raise ValueError("引用名不能为空")
        if ref in self._entries:
            raise ContextPermissionError(f"不能覆盖历史引用 {ref}")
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


@dataclass(frozen=True)
class WorkflowContext:
    """阶段只通过这些接口派发和提交检查点，不保留跨运行状态。"""
    models: Mapping[AgentType, ChatModel]
    sandbox: Sandbox
    save: Callable[..., TaskDocument]
    start: Callable[[TaskDocument, str], TaskDocument]
    dispatch: Callable[..., Awaitable[tuple[TaskDocument, Any, dict]]]
    tracker: Callable[[TaskDocument, EntityRunScope], BudgetTracker | None]


def encode_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def prefix(doc, scope):
    return f"{doc.task.plan.plan.project.project_id}/{scope.run_id}/{doc.task.task_id}"


def artifact(doc: TaskDocument, key: str, *, attempt: int = 1):
    """按名字读取已存档的非评估产物。原始留出评测只由统计服务读取。"""
    from .scope import EntityRunScope

    scope = EntityRunScope.load(doc)
    refs = {
        "diagnoses": "diagnosis", "plan": "strategy_planning",
        "execution": "optimization", "verification": "verification",
        "decision_result": "decision",
    }
    if key not in refs:
        raise KeyError(key)
    raw = doc.artifacts[f"{prefix(doc, scope)}-{refs[key]}/{attempt}/{key}"]
    value = json.loads(raw)
    if key in {"plan", "execution"}:
        digest = next((e.details.get("action_plan_sha256") for e in reversed(doc.events)
                       if e.action == "planned"), None)
        if key == "plan" and digest and digest != sha256_text(raw):
            raise TaskTransitionError("行动计划与已冻结的工具或预算不一致")
        if key == "execution" and digest:
            plan = artifact(doc, "plan")
            fields = ("action_id", "action_type", "edit_tool", "excerpts", "budget_cap", "target_asset_id",
                      "target_location", "fact_ids", "gap_ids")
            def bindings(item):
                return [tuple(a.get(k) for k in fields) for a in item["actions"]]
            if plan["plan_id"] != value["plan_id"] or bindings(plan) != bindings(value):
                raise TaskTransitionError("执行记录与冻结行动不一致")
    return value
