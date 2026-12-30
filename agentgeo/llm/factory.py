"""模型配置、构建和按任务角色路由。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from agentgeo.core import OptimizationTask

from .base import ChatModel, ModelConfigError, TokenPricing
from .openai_compatible import OpenAICompatibleModel


def read_api_key(path: str | Path, line: int = 1) -> str:
    """仅由显式指定文件和行号的调用方读取。"""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if line < 1 or line > len(lines) or not lines[line - 1].strip():
        raise ValueError(f"API key 第 {line} 行为空或不存在")
    return lines[line - 1].strip()


class ProviderProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    provider: Literal["openai_compatible"] = "openai_compatible"
    base_url: str = Field(min_length=8, repr=False)
    api_key: SecretStr = Field(repr=False)
    model: str = Field(min_length=1)
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_tokens: int = Field(default=1500, ge=1)
    timeout: float = Field(default=45.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_seconds: float = Field(default=0.25, ge=0)
    pricing: TokenPricing | None = None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        return value


def build_model(
    profile: ProviderProfile,
    *,
    client: Any | None = None,
    async_client: Any | None = None,
    sleep=None,
    async_sleep=None,
) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        base_url=profile.base_url,
        api_key=profile.api_key.get_secret_value(),
        model=profile.model,
        temperature=profile.temperature,
        max_tokens=profile.max_tokens,
        timeout=profile.timeout,
        max_retries=profile.max_retries,
        retry_backoff_seconds=profile.retry_backoff_seconds,
        pricing=profile.pricing,
        client=client,
        async_client=async_client,
        sleep=sleep,
        async_sleep=async_sleep,
    )


class ModelRouter:
    def __init__(self, models: Mapping[str, ChatModel]):
        self._models = dict(models)

    def for_ref(self, ref: str) -> ChatModel:
        try:
            return self._models[ref]
        except KeyError:
            raise ModelConfigError(f"模型配置引用未注册：{ref}") from None

    def for_task(self, task: OptimizationTask, role: str) -> ChatModel:
        if role not in type(task.model_refs).model_fields:
            raise ValueError(f"未知任务角色：{role}")
        ref = getattr(task.model_refs, role)
        if ref is None:
            raise ModelConfigError(f"任务未配置角色模型：{role}")
        return self.for_ref(ref)

    def references(self) -> frozenset[str]:
        return frozenset(self._models)


def build_router(profiles: Mapping[str, ProviderProfile]) -> ModelRouter:
    """只创建客户端对象，不发起网络请求。"""
    return ModelRouter({ref: build_model(profile) for ref, profile in profiles.items()})
