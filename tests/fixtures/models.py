"""固定响应、请求记录和本地抽取与复测模型。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from agentgeo import llm, measurement
from agentgeo.llm import ChatMessage, ChatRequest, ResponseFormat


def fake_response(
    content: str = "回答",
    *,
    finish_reason: str | None = "stop",
    usage: tuple[int, int, int] | None = (100, 50, 150),
    model: str = "fake-model",
):
    raw_usage = None
    if usage is not None:
        prompt, completion, total = usage
        raw_usage = SimpleNamespace(
            model_dump=lambda: {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
            }
        )
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        model=model,
        usage=raw_usage,
    )


class FakeCompletions:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def request(
    *, max_tokens: int = 50, response_format: ResponseFormat = ResponseFormat.TEXT
) -> ChatRequest:
    return ChatRequest(
        messages=(
            ChatMessage(role="system", content="只依据资料回答。"),
            ChatMessage(role="user", content="问题是什么？"),
        ),
        max_tokens=max_tokens,
        response_format=response_format,
    )


class Model:
    def __init__(self, name, content="<p>甲产品支持私有化部署。</p>"):
        self.model = name
        self.content = content
        self.prompts = []

    def invoke(self, request, *, budget):
        self.prompts.append(request.model_dump_json())
        budget.reserve_model_call(100).settle(tokens=30)
        return llm.ChatResponse(model=self.model, content=self.content)

    async def ainvoke(self, request, *, budget):
        return self.invoke(request, budget=budget)


class Answerer:
    def __init__(self, model="fake"):
        self.model = model
        self.questions = []

    async def answer(self, *, retrieval, query, budget, **kwargs):
        self.questions.append(query.query_id)
        budget.reserve_model_call(20).settle(tokens=10)
        changed = "已核实信息" in retrieval.context_text
        return measurement.GeneratedAnswer(
            answer="甲产品" if changed else "乙产品", status="ok", model_version=self.model,
        )


class Answers:
    def __init__(self, before, after, *, cite_candidate=False):
        self.before, self.after = before, after
        self.cite_candidate = cite_candidate

    async def answer(self, *, retrieval, budget, **kwargs):
        budget.reserve_model_call(20).settle(tokens=10)
        candidate = "已核实信息" in retrieval.context_text
        labels = tuple(f"R{h.rank}" for h in retrieval.hits if h.included and candidate == self.cite_candidate)
        return measurement.GeneratedAnswer(answer=self.after if candidate else self.before,
            status="ok", model_version="fake", cited_labels=labels)


class Extractor:
    model = "fixed"

    def __init__(self, *claims):
        self.claims = list(claims)
        self.calls = 0

    async def ainvoke(self, request, *, budget):
        self.calls += 1
        budget.reserve_model_call(12).settle(tokens=6)
        return llm.ChatResponse(model=self.model, content=json.dumps({"claims": self.claims}))
