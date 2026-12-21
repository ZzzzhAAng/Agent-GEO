"""T07 的回答模型：只接收问题和实际检索片段。"""
from __future__ import annotations

import json
import re

from geo_platform.core import QueryItem, SampleStatus
from geo_platform.llm import (
    BudgetLedger,
    BudgetTracker,
    ChatMessage,
    ChatModel,
    ChatRequest,
    ModelInvocationError,
    ResponseFormat,
)
from geo_platform.measurement.retest_contracts import GeneratedAnswer
from geo_platform.measurement.retrieval import RetrievalResult


SYSTEM_PROMPT = """你是企业信息问答助手。

要求：
1. 只依据用户消息中列出的检索片段回答，不使用外部知识，不联网。
2. 没有足够证据时明确说无法确认，不猜测企业、产品、版本、价格或能力。
3. 片段可能被上下文预算截断，只能依据实际可见文本回答。
4. 只输出一个 JSON 对象，不要输出 Markdown 代码块或其他文字。
5. 格式：{"answer":"回答正文","citations":["R1","R2"]}。
6. citations 只填写明确支持回答中肯定性事实的可见片段标签；没有使用引用时填写空数组。
"""


def _extract_json_object(text: str) -> str:
    candidate = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()
    start, end = candidate.find("{"), candidate.rfind("}")
    if start >= 0 and end > start:
        return candidate[start : end + 1]
    return candidate


class RetrievalAnswerer:
    def __init__(self, model: ChatModel, *, prompt_version: str = "retrieval-json-v1"):
        self._model = model
        self.prompt_version = prompt_version

    @property
    def model_version(self) -> str:
        return self._model.model

    async def answer(
        self,
        *,
        answer_id: str,
        query: QueryItem,
        retrieval: RetrievalResult,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> GeneratedAnswer:
        del answer_id
        visible_labels = {
            f"R{hit.rank}" for hit in retrieval.hits if hit.included
        }
        context = retrieval.context_text or "（没有可用片段）"
        request = ChatRequest(
            messages=(
                ChatMessage(role="system", content=SYSTEM_PROMPT),
                ChatMessage(
                    role="user",
                    content=(
                        f"问题：{query.text}\n\n"
                        f"以下仅为实际提供的检索片段：\n\n{context}\n\n"
                        "请返回指定 JSON。"
                    ),
                ),
            ),
            response_format=ResponseFormat.JSON_OBJECT,
        )
        try:
            response = await self._model.ainvoke(request, budget=budget)
        except ModelInvocationError as exc:
            return GeneratedAnswer(
                status=SampleStatus.ERROR,
                error=str(exc),
                model_version=self._model.model,
                client_attempts=max(1, exc.attempts),
            )
        if response.finish_reason == "length":
            return GeneratedAnswer(
                status=SampleStatus.INVALID_RESPONSE,
                error="回答因达到 max_tokens 上限被截断",
                model_version=response.model,
                raw_response=response.content,
                usage=response.usage,
                client_attempts=response.attempts,
            )
        try:
            payload = json.loads(_extract_json_object(response.content))
        except (TypeError, ValueError):
            return GeneratedAnswer(
                status=SampleStatus.INVALID_RESPONSE,
                error="回答不是合法 JSON",
                model_version=response.model,
                raw_response=response.content,
                usage=response.usage,
                client_attempts=response.attempts,
            )
        if not isinstance(payload, dict):
            return GeneratedAnswer(
                status=SampleStatus.INVALID_RESPONSE,
                error="回答 JSON 顶层必须是对象",
                model_version=response.model,
                raw_response=response.content,
                usage=response.usage,
                client_attempts=response.attempts,
            )
        answer = payload.get("answer")
        citations = payload.get("citations")
        normalized: tuple[str, ...] = ()
        if not isinstance(answer, str) or not answer.strip():
            error = "answer 必须是非空字符串"
        elif not isinstance(citations, list) or not all(
            isinstance(label, str) for label in citations
        ):
            error = "citations 必须是字符串数组"
        else:
            normalized = tuple(
                dict.fromkeys(label.strip() for label in citations)
            )
            unknown = [label for label in normalized if label not in visible_labels]
            error = (
                "引用了不存在的可见片段标签：" + ",".join(unknown)
                if unknown
                else ""
            )
        if error:
            return GeneratedAnswer(
                status=SampleStatus.INVALID_RESPONSE,
                error=error,
                model_version=response.model,
                raw_response=response.content,
                usage=response.usage,
                client_attempts=response.attempts,
            )
        return GeneratedAnswer(
            answer=answer.strip(),
            cited_labels=normalized,
            status=SampleStatus.OK,
            model_version=response.model,
            raw_response=response.content,
            usage=response.usage,
            client_attempts=response.attempts,
        )
