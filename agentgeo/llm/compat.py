"""T02 模型与原生 AgentGEO `invoke` / `ainvoke` 接口的兼容包装。"""
from __future__ import annotations

import hashlib
import time
from threading import Lock
from types import SimpleNamespace

from .base import ChatMessage, ChatModel, ChatRequest, ResponseFormat
from .usage_tracker import BudgetTracker


class LLMCallRecorder:
    def __init__(self):
        self._records: list[dict] = []
        self._lock = Lock()
        self._next_id = 0

    def start_record(self, role: str, prompt: str, model: str) -> dict:
        with self._lock:
            self._next_id += 1
            call_id = self._next_id
        return {
            "call_id": call_id,
            "role": role,
            "model": model,
            "prompt_chars": len(prompt),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "prompt_preview": prompt[:300],
            "status": "pending",
        }

    def add(self, record: dict) -> None:
        with self._lock:
            self._records.append(record)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._records]


class PlatformChatLLM:
    """供原生 V2 诊断、策略和工具共用的同步/异步模型包装器。"""

    def __init__(
        self,
        model: ChatModel,
        *,
        budget: BudgetTracker,
        role: str,
        recorder: LLMCallRecorder | None = None,
    ):
        self._model = model
        self.model = model.model
        self._budget = budget
        self._role = role
        self._recorder = recorder or LLMCallRecorder()

    @staticmethod
    def _prompt_text(prompt_input) -> str:
        if isinstance(prompt_input, str):
            return prompt_input
        if hasattr(prompt_input, "to_string"):
            return prompt_input.to_string()
        if isinstance(prompt_input, (list, tuple)):
            parts = []
            for message in prompt_input:
                if isinstance(message, dict):
                    parts.append(str(message.get("content", "")))
                else:
                    parts.append(str(getattr(message, "content", message)))
            return "\n".join(parts)
        return str(prompt_input)

    def _request(self, prompt: str) -> ChatRequest:
        return ChatRequest(
            messages=(ChatMessage(role="user", content=prompt),),
            response_format=ResponseFormat.TEXT,
        )

    def _finish_record(
        self,
        record: dict,
        *,
        started: float,
        response=None,
        error: Exception | None = None,
    ) -> None:
        record["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        if error is not None:
            record["status"] = "error"
            record["error"] = str(error)
            record["attempts"] = getattr(error, "attempts", None)
        else:
            record["status"] = "ok"
            record["response_chars"] = len(response.content)
            record["response_preview"] = response.content[:500]
            record["response_model"] = response.model
            record["attempts"] = response.attempts
            record["usage"] = (
                response.usage.model_dump() if response.usage is not None else None
            )
        self._recorder.add(record)

    def invoke(self, prompt_input):
        prompt = self._prompt_text(prompt_input)
        record = self._recorder.start_record(self._role, prompt, self.model)
        started = time.perf_counter()
        try:
            response = self._model.invoke(
                self._request(prompt), budget=self._budget
            )
        except Exception as exc:
            self._finish_record(record, started=started, error=exc)
            raise
        self._finish_record(record, started=started, response=response)
        return SimpleNamespace(content=response.content)

    async def ainvoke(self, prompt_input):
        prompt = self._prompt_text(prompt_input)
        record = self._recorder.start_record(self._role, prompt, self.model)
        started = time.perf_counter()
        try:
            response = await self._model.ainvoke(
                self._request(prompt), budget=self._budget
            )
        except Exception as exc:
            self._finish_record(record, started=started, error=exc)
            raise
        self._finish_record(record, started=started, response=response)
        return SimpleNamespace(content=response.content)
