"""统一模型调用契约。"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from geo_platform.core import TokenUsage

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


class TokenPricing(_LLMModel):
    """按每百万 Token 的 CNY 单价估算费用。"""

    input_per_million: Decimal = Field(ge=0, allow_inf_nan=False)
    output_per_million: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: Literal["CNY"] = "CNY"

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
