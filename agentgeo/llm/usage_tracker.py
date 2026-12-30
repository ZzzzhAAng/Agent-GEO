"""线程安全的调用次数、Token 和费用预算跟踪。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock

from agentgeo.core import BudgetLimits


class BudgetExceeded(RuntimeError):
    """下一次派发会超过预算，因此请求尚未发送。"""

    def __init__(self, resource: str, limit, requested, used):
        super().__init__(
            f"预算不足（{resource}）：本次需要 {requested}，上限 {limit}，已使用 {used}"
        )
        self.resource = resource
        self.limit = limit
        self.requested = requested
        self.used = used


@dataclass(frozen=True)
class BudgetSnapshot:
    rounds_used: int
    max_rounds: int
    tool_calls_used: int
    max_tool_calls: int
    model_calls_used: int
    max_model_calls: int
    tokens_used: int
    max_tokens: int
    cost_used_cny: Decimal
    max_cost_cny: Decimal | None


class ModelCallReservation:
    """一次模型请求的预估额度；请求结束后按实际用量结算。"""

    def __init__(
        self,
        tracker: BudgetTracker,
        reserved_tokens: int,
        reserved_cost: Decimal,
    ):
        self._tracker = tracker
        self._reserved_tokens = reserved_tokens
        self._reserved_cost = reserved_cost
        self._settled = False

    @property
    def reserved_tokens(self) -> int:
        return self._reserved_tokens

    @property
    def reserved_cost(self) -> Decimal:
        return self._reserved_cost

    def settle(
        self,
        *,
        tokens: int | None = None,
        cost_cny: Decimal | None = None,
    ) -> None:
        if self._settled:
            raise RuntimeError("模型调用额度已经结算")
        actual_tokens = self._reserved_tokens if tokens is None else int(tokens)
        actual_cost = (
            self._reserved_cost
            if cost_cny is None
            else Decimal(str(cost_cny))
        )
        if actual_tokens < 0 or not actual_cost.is_finite() or actual_cost < 0:
            raise ValueError("Token 用量和费用不能为负数")
        self._tracker._settle_reservation(
            self, actual_tokens, actual_cost,
            unknown=tokens is None or (self.reserved_cost > 0 and cost_cny is None),
        )


class BudgetTracker:
    def __init__(self, limits: BudgetLimits, *, require_reconciliation: bool = False):
        self.limits = limits
        self._strict = require_reconciliation
        self._pending = 0
        self._lock = Lock()
        self._task_caps = ContextVar("task_caps", default=None)
        self._rounds_used = 0
        self._tool_calls_used = 0
        self._model_calls_used = 0
        self._tokens_used = 0
        self._cost_used = Decimal("0")

    @property
    def requires_reconciliation(self) -> bool:
        with self._lock:
            return self._strict and self._pending > 0

    @contextmanager
    def task_limits(self, calls: int, tokens: int):
        before = self.snapshot()
        caps = (before.model_calls_used + calls, before.tokens_used + tokens)
        parent = self._task_caps.get()
        if parent is not None:
            caps = (min(caps[0], parent[0]), min(caps[1], parent[1]))
        token = self._task_caps.set(caps)
        try:
            yield
        finally:
            self._task_caps.reset(token)

    def consume_round(self) -> None:
        with self._lock:
            requested = self._rounds_used + 1
            if requested > self.limits.max_rounds:
                raise BudgetExceeded(
                    "rounds",
                    self.limits.max_rounds,
                    requested,
                    self._rounds_used,
                )
            self._rounds_used = requested

    def consume_tool_call(self) -> None:
        with self._lock:
            requested = self._tool_calls_used + 1
            if requested > self.limits.max_tool_calls:
                raise BudgetExceeded(
                    "tool_calls",
                    self.limits.max_tool_calls,
                    requested,
                    self._tool_calls_used,
                )
            self._tool_calls_used = requested

    def reserve_model_call(
        self,
        estimated_tokens: int,
        estimated_cost_cny: Decimal | None = None,
    ) -> ModelCallReservation:
        if estimated_tokens < 0:
            raise ValueError("预估 Token 不能为负数")
        if estimated_cost_cny is not None and (not estimated_cost_cny.is_finite() or estimated_cost_cny < 0):
            raise ValueError("预估费用不能为负数")
        with self._lock:
            if self._strict and self._pending:
                raise BudgetExceeded("pending_reconciliation", 0, self._pending, self._pending)
            requested_calls = self._model_calls_used + 1
            caps = self._task_caps.get()
            if caps and requested_calls > caps[0]:
                raise BudgetExceeded("task_model_calls", caps[0], requested_calls, self._model_calls_used)
            if caps and self._tokens_used + estimated_tokens > caps[1]:
                raise BudgetExceeded("task_tokens", caps[1], self._tokens_used + estimated_tokens, self._tokens_used)
            if requested_calls > self.limits.max_model_calls:
                raise BudgetExceeded(
                    "model_calls",
                    self.limits.max_model_calls,
                    requested_calls,
                    self._model_calls_used,
                )
            requested_tokens = self._tokens_used + estimated_tokens
            if self._tokens_used >= self.limits.max_tokens or requested_tokens > self.limits.max_tokens:
                raise BudgetExceeded(
                    "tokens",
                    self.limits.max_tokens,
                    requested_tokens,
                    self._tokens_used,
                )
            if self.limits.max_cost_cny is not None:
                if estimated_cost_cny is None:
                    raise ValueError("任务设置了金额上限，但模型未配置价格")
                requested_cost = self._cost_used + estimated_cost_cny
                if requested_cost > self.limits.max_cost_cny:
                    raise BudgetExceeded(
                        "cost_cny",
                        self.limits.max_cost_cny,
                        requested_cost,
                        self._cost_used,
                    )
            else:
                requested_cost = self._cost_used + (estimated_cost_cny or Decimal("0"))
            self._pending += 1
            self._model_calls_used = requested_calls
            self._tokens_used = requested_tokens
            self._cost_used = requested_cost
            return ModelCallReservation(
                self,
                reserved_tokens=estimated_tokens,
                reserved_cost=estimated_cost_cny or Decimal("0"),
            )

    def _settle_reservation(
        self,
        reservation: ModelCallReservation,
        actual_tokens: int,
        actual_cost: Decimal,
        *, unknown: bool,
    ) -> None:
        with self._lock:
            if reservation._settled:
                raise RuntimeError("模型调用额度已经结算")
            reservation._settled = True
            if not unknown:
                self._pending -= 1
            self._tokens_used += actual_tokens - reservation.reserved_tokens
            self._cost_used += actual_cost - reservation.reserved_cost

    def snapshot(self) -> BudgetSnapshot:
        with self._lock:
            return BudgetSnapshot(
                rounds_used=self._rounds_used,
                max_rounds=self.limits.max_rounds,
                tool_calls_used=self._tool_calls_used,
                max_tool_calls=self.limits.max_tool_calls,
                model_calls_used=self._model_calls_used,
                max_model_calls=self.limits.max_model_calls,
                tokens_used=self._tokens_used,
                max_tokens=self.limits.max_tokens,
                cost_used_cny=self._cost_used,
                max_cost_cny=self.limits.max_cost_cny,
            )
