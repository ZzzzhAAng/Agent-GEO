"""OpenAI-compatible Chat Completions 适配器和显式重试。"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from threading import Lock
from typing import Any, Callable

from geo_platform.core import TokenUsage

from .base import (
    ChatRequest,
    ChatResponse,
    ModelInvocationError,
    ResponseFormat,
    TokenPricing,
)
from .usage_tracker import BudgetTracker


class OpenAICompatibleModel:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.2,
        max_tokens: int = 1500,
        timeout: float = 45.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        pricing: TokenPricing | None = None,
        client: Any | None = None,
        async_client: Any | None = None,
        sleep: Callable[[float], None] | None = None,
        async_sleep: Callable[[float], Any] | None = None,
    ):
        if max_retries < 0:
            raise ValueError("max_retries 不能为负数")
        if retry_backoff_seconds < 0:
            raise ValueError("重试退避不能为负数")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._base_url = base_url
        self._api_key = api_key
        self._timeout = timeout
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._pricing = pricing
        self._secrets = tuple(value for value in (api_key, base_url) if value)
        self._client = client
        self._async_client = async_client
        self._client_lock = Lock()
        self._sleep = sleep or time.sleep
        self._async_sleep = async_sleep or asyncio.sleep

    def profile(self) -> dict[str, Any]:
        """可记录的配置摘要，不含接口地址、密钥或请求正文。"""
        return {
            "provider": "openai_compatible",
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "max_retries": self._max_retries,
            "has_pricing": self._pricing is not None,
        }

    def _get_client(self) -> Any:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    from openai import OpenAI

                    self._client = OpenAI(
                        base_url=self._base_url,
                        api_key=self._api_key,
                        timeout=self._timeout,
                        max_retries=0,
                    )
        return self._client

    async def _get_async_client(self) -> Any:
        if self._async_client is None:
            with self._client_lock:
                if self._async_client is None:
                    from openai import AsyncOpenAI

                    self._async_client = AsyncOpenAI(
                        base_url=self._base_url,
                        api_key=self._api_key,
                        timeout=self._timeout,
                        max_retries=0,
                    )
        return self._async_client

    @staticmethod
    def _estimate_prompt_tokens(request: ChatRequest) -> int:
        """保守的字符级估算，仅用于派发前额度检查；账单按返回用量结算。"""
        return sum(len(message.content) for message in request.messages) + 16 * len(
            request.messages
        )

    @staticmethod
    def _status_code(exc: Exception) -> int | None:
        status = getattr(exc, "status_code", None)
        return status if isinstance(status, int) else None

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        status = OpenAICompatibleModel._status_code(exc)
        if status is not None:
            return status in (408, 409, 425, 429) or status >= 500
        if isinstance(exc, (TimeoutError, ConnectionError)):
            return True
        name = type(exc).__name__.lower()
        return any(token in name for token in ("timeout", "connection", "ratelimit"))

    def _safe_error(self, exc: Exception) -> str:
        message = f"{type(exc).__name__}: {exc}"
        for secret in self._secrets:
            message = message.replace(secret, "[REDACTED]")
        return message[:500]

    def _parameters(self, request: ChatRequest) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": message.role, "content": message.content}
                for message in request.messages
            ],
            "temperature": (
                self.temperature
                if request.temperature is None
                else request.temperature
            ),
            "max_tokens": (
                self.max_tokens if request.max_tokens is None else request.max_tokens
            ),
            "stream": False,
        }
        if request.response_format == ResponseFormat.JSON_OBJECT:
            params["response_format"] = {"type": "json_object"}
        return params

    def _estimated_cost(
        self, prompt_tokens: int, completion_tokens: int
    ) -> Decimal | None:
        if self._pricing is None:
            return None
        return self._pricing.estimate_cost(prompt_tokens, completion_tokens)

    def _reserve(
        self,
        requested_tokens: int,
        requested_completion_tokens: int,
        budget: BudgetTracker | None,
    ):
        if budget is None:
            return None
        if budget.limits.max_cost_cny is not None and self._pricing is None:
            raise ValueError("任务设置了金额上限，但模型未配置价格")
        return budget.reserve_model_call(
            estimated_tokens=requested_tokens,
            estimated_cost_cny=self._estimated_cost(
                requested_tokens - requested_completion_tokens,
                requested_completion_tokens,
            ),
        )

    def _settle_success(
        self,
        reservation,
        response: ChatResponse,
    ) -> None:
        if reservation is None:
            return
        usage = response.usage
        tokens = (
            usage.total_tokens
            if usage is not None and usage.total_tokens is not None
            else reservation.reserved_tokens
        )
        cost = None
        if (
            self._pricing is not None
            and usage is not None
            and usage.prompt_tokens is not None
            and usage.completion_tokens is not None
        ):
            cost = self._pricing.estimate_cost(
                usage.prompt_tokens, usage.completion_tokens
            )
        reservation.settle(tokens=tokens, cost_cny=cost)

    def _settle_failure(self, reservation, exc: Exception) -> None:
        if reservation is None:
            return
        if self._status_code(exc) is not None:
            # 服务端明确返回 HTTP 错误，不把无返回用量的请求算作已用量。
            reservation.settle(tokens=0, cost_cny=Decimal("0"))
        else:
            # 连接中断或超时无法确认服务端是否已处理，保留预估额度。
            reservation.settle()

    @staticmethod
    def _usage_from_response(response: Any) -> TokenUsage | None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return None
        if hasattr(usage, "model_dump"):
            data = usage.model_dump()
        elif isinstance(usage, dict):
            data = dict(usage)
        else:
            data = {
                field: getattr(usage, field, None)
                for field in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
        prompt = data.get("prompt_tokens")
        completion = data.get("completion_tokens")
        total = data.get("total_tokens")
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        if prompt is None and completion is None and total is None:
            return None
        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
        )

    def _to_chat_response(self, raw: Any, attempts: int) -> ChatResponse:
        choices = getattr(raw, "choices", None) or []
        content = ""
        finish_reason = None
        if choices:
            message = getattr(choices[0], "message", None)
            content = getattr(message, "content", None) or ""
            finish_reason = getattr(choices[0], "finish_reason", None)
        return ChatResponse(
            content=content,
            model=getattr(raw, "model", None) or self.model,
            finish_reason=finish_reason,
            usage=self._usage_from_response(raw),
            attempts=attempts,
        )

    def _delay(self, attempt: int) -> float:
        return min(self._retry_backoff_seconds * (2 ** (attempt - 1)), 30.0)

    def invoke(
        self, request: ChatRequest, *, budget: BudgetTracker | None = None
    ) -> ChatResponse:
        params = self._parameters(request)
        prompt_estimate = self._estimate_prompt_tokens(request)
        completion_budget = params["max_tokens"]
        client = self._get_client()
        for attempt in range(1, self._max_retries + 2):
            reservation = self._reserve(
                prompt_estimate + completion_budget,
                completion_budget,
                budget,
            )
            try:
                raw = client.chat.completions.create(**params)
            except Exception as exc:
                self._settle_failure(reservation, exc)
                retryable = self._is_retryable(exc)
                if retryable and attempt <= self._max_retries:
                    self._sleep(self._delay(attempt))
                    continue
                raise ModelInvocationError(
                    self._safe_error(exc),
                    attempts=attempt,
                    status_code=self._status_code(exc),
                    retryable=retryable,
                    error_type=type(exc).__name__,
                ) from None
            response = self._to_chat_response(raw, attempts=attempt)
            self._settle_success(reservation, response)
            return response
        raise AssertionError("unreachable")

    async def ainvoke(
        self, request: ChatRequest, *, budget: BudgetTracker | None = None
    ) -> ChatResponse:
        params = self._parameters(request)
        prompt_estimate = self._estimate_prompt_tokens(request)
        completion_budget = params["max_tokens"]
        client = await self._get_async_client()
        for attempt in range(1, self._max_retries + 2):
            reservation = self._reserve(
                prompt_estimate + completion_budget,
                completion_budget,
                budget,
            )
            try:
                raw = await client.chat.completions.create(**params)
            except Exception as exc:
                self._settle_failure(reservation, exc)
                retryable = self._is_retryable(exc)
                if retryable and attempt <= self._max_retries:
                    await self._async_sleep(self._delay(attempt))
                    continue
                raise ModelInvocationError(
                    self._safe_error(exc),
                    attempts=attempt,
                    status_code=self._status_code(exc),
                    retryable=retryable,
                    error_type=type(exc).__name__,
                ) from None
            response = self._to_chat_response(raw, attempts=attempt)
            self._settle_success(reservation, response)
            return response
        raise AssertionError("unreachable")
