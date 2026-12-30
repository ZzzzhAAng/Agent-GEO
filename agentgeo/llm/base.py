"""统一模型调用契约。"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Iterable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agentgeo.core import TokenUsage

if TYPE_CHECKING:
    from .usage_tracker import BudgetTracker


class _LLMModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResponseFormat(str, Enum):
    TEXT = "text"
    JSON_OBJECT = "json_object"


class ChatMessage(_LLMModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(_LLMModel):
    messages: tuple[ChatMessage, ...] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    response_format: ResponseFormat = ResponseFormat.TEXT


class ChatResponse(_LLMModel):
    content: str
    model: str = Field(min_length=1)
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    attempts: int = Field(default=1, ge=1)


def sum_token_usage(usages: Iterable[TokenUsage | None]) -> TokenUsage:
    """逐列汇总。任意一次缺少某项时，不用部分合计代替该项总量。"""
    rows = [usage or TokenUsage() for usage in usages]

    def complete_sum(values):
        parts = list(values)
        return sum(parts) if parts and None not in parts else None

    def total(row):
        if row.total_tokens is not None:
            return row.total_tokens
        return complete_sum((row.prompt_tokens, row.completion_tokens))

    return TokenUsage(
        prompt_tokens=complete_sum(row.prompt_tokens for row in rows),
        completion_tokens=complete_sum(row.completion_tokens for row in rows),
        total_tokens=complete_sum(total(row) for row in rows),
    )


class TokenPricing(_LLMModel):
    """按每百万 Token 的 CNY 单价估算费用。"""

    input_per_million: Decimal = Field(ge=0, allow_inf_nan=False)
    output_per_million: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: Literal["CNY"] = "CNY"

    def estimate_usage(self, usage: TokenUsage | None) -> Decimal | None:
        if usage is None or usage.prompt_tokens is None or usage.completion_tokens is None:
            return None
        return self.estimate_cost(usage.prompt_tokens, usage.completion_tokens)

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("Token 用量不能为负数")
        return (
            Decimal(prompt_tokens) * self.input_per_million
            + Decimal(completion_tokens) * self.output_per_million
        ) / Decimal(1_000_000)


class ChatModel(Protocol):
    model: str

    def invoke(
        self, request: ChatRequest, *, budget: BudgetTracker | None = None
    ) -> ChatResponse: ...

    async def ainvoke(
        self, request: ChatRequest, *, budget: BudgetTracker | None = None
    ) -> ChatResponse: ...


class ModelConfigError(RuntimeError):
    """角色或配置引用无法解析。"""


class ModelInvocationError(RuntimeError):
    """对模型服务的重试已结束，错误文本已脱敏。"""

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        status_code: int | None = None,
        retryable: bool = False,
        error_type: str | None = None,
    ):
        super().__init__(message)
        self.attempts = attempts
        self.status_code = status_code
        self.retryable = retryable
        self.error_type = error_type or type(self).__name__
