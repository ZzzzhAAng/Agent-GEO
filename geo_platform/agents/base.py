"""Agent 共用的 JSON 模型调用与错误定义。"""
from __future__ import annotations

import json
import re

from geo_platform.llm import (
    BudgetLedger,
    BudgetTracker,
    ChatMessage,
    ChatModel,
    ChatRequest,
    ResponseFormat,
)


class AgentOutputError(RuntimeError):
    """模型没有返回可用的结构化决策。"""


def _extract_json_object(text: str) -> str:
    candidate = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()
    start, end = candidate.find("{"), candidate.rfind("}")
    if start >= 0 and end > start:
        return candidate[start : end + 1]
    return candidate


async def invoke_json(
    model: ChatModel,
    budget: BudgetTracker | BudgetLedger | None,
    *,
    system_prompt: str,
    user_prompt: str,
) -> dict:
    request = ChatRequest(
        messages=(
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ),
        response_format=ResponseFormat.JSON_OBJECT,
    )
    response = await model.ainvoke(request, budget=budget)
    if response.finish_reason == "length":
        raise AgentOutputError("模型回答因达到 max_tokens 上限被截断")
    try:
        payload = json.loads(_extract_json_object(response.content))
    except (TypeError, ValueError) as exc:
        raise AgentOutputError("模型没有返回合法 JSON 决策") from exc
    if not isinstance(payload, dict):
        raise AgentOutputError("模型 JSON 顶层必须是对象")
    return payload
