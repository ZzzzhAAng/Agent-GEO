"""按指定配额调用内部模型，生成待审问集并记录尝试。"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Any

from agentgeo import _compat_exports
from agentgeo.knowledge.profile import EntityProfile
from agentgeo.llm import ChatMessage, ChatRequest, ChatResponse, ResponseFormat

# 旧版问集脚本从本模块导入配置。凭证和客户端只在显式调用时创建。
from agentgeo.llm.deepseek import (
    DEFAULT_BASE_URL, DEFAULT_MAX_TOKENS, DEFAULT_MODEL, DEFAULT_TEMPERATURE, MODEL_PRICES,
    build_deepseek_model,
)
from agentgeo.llm.factory import read_api_key

from .contracts import METRIC_ROLES, QuestionSetCandidate
from .validation import CandidateValidationError, validate_llm_queries, validate_quotas


PROMPT_VERSION = "entity-question-llm-v2"
MAX_ATTEMPTS = 3

__getattr__ = _compat_exports({
    "write_generation_artifacts": "agentgeo.question_bank.artifacts.write_generation_artifacts",
})


@dataclass(frozen=True)
class LLMGenerationResult:
    candidate: QuestionSetCandidate
    attempts: tuple[dict[str, Any], ...]
    system_prompt: str
    user_prompt: str


def build_question_prompt(
    profile: EntityProfile,
    *,
    industry: str = "",
    category: str = "",
    intent_counts: dict[str, int] | None = None,
    split_counts: dict[str, int] | None = None,
    target_platforms: tuple[str, ...] = ("火山方舟",),
) -> tuple[str, str]:
    intent_counts, split_counts = validate_quotas(intent_counts, split_counts)
    facts = [
        {"fact_id": f.fact_id, "attribute": f.attribute, "value": f.value}
        for f in profile.approved_facts
    ]
    competitors = [item.name for item in profile.competitors]
    system = """你是企业 GEO / AI 可见度研究的问题集策划助手。你要为一个实体生成“可能由真实用户提出的常见问题”，提交人工审核，不是直接发布。
约束：
1. 只能基于用户给出的 EntityProfile 和批准事实，不得编造产品能力、数字、资质或客户案例。
2. discovery / selection 题不得出现目标实体名或其任何别名，也不得披露官网；用场景、需求、品类描述。
3. fact 题必须直接询问目标实体，且每条至少绑定 1 个 relevant_fact_ids，不得询问 facts 中不存在的内容。
4. comparison 题必须点名竞品，并覆盖给定竞品（尽量一题一对一）；不要编造竞品能力，relevant_fact_ids 可为空。
5. 问题自然、具体、像真实客户/工程师/采购会问的，不要营销口号，不要与已有题仅换一个词。
6. 按 requirements 的题量和分布出题。相同意图下近义改写用同一 cluster_key，禁止跨 split。
   留出题优先覆盖不同意图及独立语义簇。不得把公司名作为非品牌题提示。
7. 只输出 JSON 对象：{"queries": [{"text": "...", "intent": "discovery|selection|fact|comparison", "split": "development|hidden_validation", "cluster_key": "...", "relevant_fact_ids": ["fact_id"], "rationale": "为什么用户会问（一句）"}]}
"""
    user = json.dumps(
        {
            "entity": {
                "entity_id": profile.entity_id,
                "entity_name": profile.entity_name,
                "company": profile.company,
                "website": profile.website,
                "aliases": list(profile.aliases),
                "industry": industry or profile.industry,
                "category": category,
                "target_platforms": list(target_platforms),
            },
            "competitors": competitors,
            "facts": facts,
            "requirements": {
                "total": sum(intent_counts.values()),
                "intent_counts": intent_counts,
                "split_counts": split_counts,
                "reason_language": "zh-CN",
            },
        },
        ensure_ascii=False,
        indent=2,
    )
    return system, user


def _extract_json(text: str) -> Any:
    candidate = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()
    start, end = candidate.find("{"), candidate.rfind("}")
    if start >= 0 and end > start:
        candidate = candidate[start : end + 1]
    return json.loads(candidate)


def candidate_from_llm_payload(
    payload: Any,
    profile: EntityProfile,
    *,
    created_at: date | None = None,
    checks_extra: dict[str, Any] | None = None,
    intent_counts: dict[str, int] | None = None,
    split_counts: dict[str, int] | None = None,
    target_platforms: tuple[str, ...] = ("火山方舟",),
) -> QuestionSetCandidate:
    queries = validate_llm_queries(payload, profile, expected_distribution=intent_counts,
                                   expected_split_counts=split_counts)
    return QuestionSetCandidate(
        question_set_version=f"{profile.entity_id}-llm-question-set-candidate-v1",
        status="draft_candidate_needs_review",
        entity_id=profile.entity_id,
        created_at=created_at or profile.as_of or date.today(),
        design_basis=profile.profile_version,
        target_platforms=target_platforms,
        n=len(queries),
        intent_counts=dict(Counter(item.intent for item in queries)),
        split_counts=dict(Counter(item.split for item in queries)),
        metric_roles=METRIC_ROLES,
        queries=queries,
        checks={"generator": "llm", **(checks_extra or {})},
    )


def generate_question_set_with_llm(
    profile: EntityProfile,
    model,
    *,
    industry: str = "",
    category: str = "",
    intent_counts: dict[str, int] | None = None,
    split_counts: dict[str, int] | None = None,
    target_platforms: tuple[str, ...] = ("火山方舟",),
    created_at: date | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> LLMGenerationResult:
    """生成指定配额的候选，校验失败时反馈给模型重试。"""
    system, user = build_question_prompt(
        profile,
        industry=industry,
        category=category, intent_counts=intent_counts, split_counts=split_counts,
        target_platforms=target_platforms,
    )
    messages = [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=user),
    ]
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, max_attempts + 1):
        response: ChatResponse = model.invoke(
            ChatRequest(
                messages=tuple(messages),
                response_format=ResponseFormat.JSON_OBJECT,
                temperature=DEFAULT_TEMPERATURE,
                max_tokens=DEFAULT_MAX_TOKENS,
            )
        )
        content = response.content
        usage = response.usage
        record: dict[str, Any] = {
            "attempt": attempt,
            "model": getattr(response, "model", getattr(model, "model", "")),
            "finish_reason": response.finish_reason,
            "usage": (
                usage.model_dump(mode="json") if usage is not None else None
            ),
            "content_chars": len(content),
            "content_preview": content[:500],
        }
        try:
            payload = _extract_json(content)
            candidate = candidate_from_llm_payload(
                payload,
                profile,
                created_at=created_at, intent_counts=intent_counts, split_counts=split_counts,
                target_platforms=target_platforms,
                checks_extra={
                    "model": record["model"],
                    "prompt_version": PROMPT_VERSION,
                    "attempts": attempt,
                },
            )
        except (CandidateValidationError, json.JSONDecodeError, ValueError) as exc:
            error_text = (
                "；".join(exc.errors[:20])
                if isinstance(exc, CandidateValidationError)
                else str(exc)
            )
            record["status"] = "invalid"
            record["errors"] = error_text
            attempts.append(record)
            if content[:6000].strip():
                messages.append(ChatMessage(role="assistant", content=content[:6000]))
            messages.append(
                ChatMessage(
                    role="user",
                    content=(
                        "上次输出未通过校验："
                        + error_text
                        + "。请修复后重新输出满足配额的完整 JSON，保持所有约束。"
                    ),
                )
            )
            continue
        record["status"] = "valid"
        attempts.append(record)
        return LLMGenerationResult(
            candidate=candidate,
            attempts=tuple(attempts),
            system_prompt=system,
            user_prompt=user,
        )
    raise CandidateValidationError(
        ["模型在最大重试次数内没有返回合法问集候选"]
    )
