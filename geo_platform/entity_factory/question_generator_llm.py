"""LLM 问题生成器：EntityProfile → 18 条人工待审问题。

- 通过调用方提供的 ChatModel 调用模型
- 输出 18 题：4 discovery / 4 selection / 7 fact / 3 comparison
- 12 development / 6 hidden_validation
- 输出必须经过脚本校验；校验失败会把错误反馈给模型重试
- 生成的只是 draft candidate；进入测量前必须走人工 review gate
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from geo_platform.llm import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ProviderProfile,
    ResponseFormat,
    TokenPricing,
    build_model,
)

from .contracts import EntityProfile, QuestionCandidate, QuestionSetCandidate
from .question_generator import METRIC_ROLES, save_question_set_candidate

PROMPT_VERSION = "entity-question-llm-v1"
DEFAULT_MODEL = "deepseek-v4-pro"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_DISTRIBUTION = {
    "discovery": 4,
    "selection": 4,
    "fact": 7,
    "comparison": 3,
}
DEFAULT_SPLIT_COUNTS = {"development": 12, "hidden_validation": 6}
DEFAULT_TEMPERATURE = 0.3
DEFAULT_MAX_TOKENS = 8000
MAX_ATTEMPTS = 3
# DeepSeek 官方 2026-12-16 高峰缓存未命中人民币牌价（元/百万 Token）
MODEL_PRICES = {
    "deepseek-v4-pro": (Decimal("9"), Decimal("27")),
    "deepseek-flash": (Decimal("2"), Decimal("8")),
}


class CandidateValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("LLM 候选问集未通过校验：" + "；".join(errors[:20]))


@dataclass(frozen=True)
class LLMGenerationResult:
    candidate: QuestionSetCandidate
    attempts: tuple[dict[str, Any], ...]
    system_prompt: str
    user_prompt: str


def read_api_key(path: str | Path, line: int = 1) -> str:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if line < 1 or line > len(lines) or not lines[line - 1].strip():
        raise ValueError(f"API key 第 {line} 行为空或不存在")
    return lines[line - 1].strip()


def build_deepseek_model(
    api_key: str,
    *,
    model: str = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
):
    input_price, output_price = MODEL_PRICES.get(model, (None, None))
    profile = ProviderProfile(
        base_url=DEFAULT_BASE_URL,
        api_key=api_key,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=240.0,
        max_retries=2,
        pricing=(
            TokenPricing(
                input_per_million=input_price,
                output_per_million=output_price,
            )
            if input_price is not None
            else None
        ),
    )
    return build_model(profile)


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def build_question_prompt(
    profile: EntityProfile,
    *,
    industry: str = "具身智能",
    category: str = "物理 AI 数据引擎",
    target_platforms: tuple[str, ...] = ("火山方舟",),
) -> tuple[str, str]:
    facts = [
        {"fact_id": f.fact_id, "attribute": f.attribute, "value": f.value}
        for f in profile.facts
    ]
    competitors = [item.name for item in profile.competitors]
    system = """你是企业 GEO / AI 可见度研究的问题集策划助手。你要为一个实体生成“可能由真实用户提出的常见问题”，提交人工审核，不是直接发布。
约束：
1. 只能基于用户给出的 EntityProfile 和批准事实，不得编造产品能力、数字、资质或客户案例。
2. discovery / selection 题不得出现目标实体名或其任何别名，也不得披露官网；用场景、需求、品类描述。
3. fact 题必须直接询问目标实体，且每条至少绑定 1 个 relevant_fact_ids，不得询问 facts 中不存在的内容。
4. comparison 题必须点名竞品，并覆盖给定竞品（尽量一题一对一）；不要编造竞品能力，relevant_fact_ids 可为空。
5. 问题自然、具体、像真实客户/工程师/采购会问的，不要营销口号，不要与已有题仅换一个词。
6. cluster_key 用英文小写短横线；同一个 cluster_key 不能跨 split。总题数 18：
   discovery 4、selection 4、fact 7、comparison 3；
   development 12、hidden_validation 6。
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
                "industry": industry,
                "category": category,
                "target_platforms": list(target_platforms),
            },
            "competitors": competitors,
            "facts": facts,
            "requirements": {
                "total": 18,
                "intent_counts": DEFAULT_DISTRIBUTION,
                "split_counts": DEFAULT_SPLIT_COUNTS,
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


def _slug(text: str) -> str:
    slug = re.sub(r"[^0-9a-z\u4e00-\u9fff_-]+", "_", text.strip().casefold())
    return slug.strip("_")[:60] or "cluster"


def validate_llm_queries(
    payload: Any,
    profile: EntityProfile,
    *,
    expected_distribution: dict[str, int] | None = None,
    expected_split_counts: dict[str, int] | None = None,
) -> tuple[QuestionCandidate, ...]:
    """严格校验 LLM 输出，给回退反馈；错误全部收集成 CandidateValidationError。"""
    if expected_distribution is None:
        expected_distribution = DEFAULT_DISTRIBUTION
    if expected_split_counts is None:
        expected_split_counts = DEFAULT_SPLIT_COUNTS
    if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
        raise CandidateValidationError(["顶层必须是形如 {\"queries\": [...]} 的对象"])

    raw_queries = payload["queries"]
    errors: list[str] = []
    if len(raw_queries) != 18:
        errors.append(f"queries 数应为 18，实际 {len(raw_queries)}")

    known_facts = {fact.fact_id for fact in profile.facts}
    forbidden_terms = tuple(
        _normalized(term)
        for term in (profile.entity_name, *profile.aliases)
        if term.strip()
    )

    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_queries, start=1):
        if not isinstance(item, dict):
            errors.append(f"第 {idx} 题不是对象")
            continue
        text = str(item.get("text") or "").strip()
        intent = item.get("intent")
        split = item.get("split")
        cluster_key = str(item.get("cluster_key") or "").strip()
        rationale = str(item.get("rationale") or "").strip()
        fact_ids = item.get("relevant_fact_ids") or []
        if not text:
            errors.append(f"第 {idx} 题为空")
        if intent not in METRIC_ROLES:
            errors.append(f"第 {idx} 题 intent 非法：{intent!r}")
            continue
        if split not in {"development", "hidden_validation"}:
            errors.append(f"第 {idx} 题 split 非法：{split!r}")
            continue
        if not cluster_key:
            errors.append(f"第 {idx} 题缺 cluster_key")
        if not rationale:
            errors.append(f"第 {idx} 题缺 rationale")
        if not isinstance(fact_ids, list) or any(not isinstance(x, str) for x in fact_ids):
            errors.append(f"第 {idx} 题 relevant_fact_ids 必须为字符串数组")
            fact_ids = []
        unknown = sorted(set(fact_ids) - known_facts)
        if unknown:
            errors.append(f"第 {idx} 题引用未知 fact_id：{unknown}")
        if intent in {"discovery", "selection"}:
            if fact_ids:
                errors.append(f"第 {idx} 题 discovery/selection 的 relevant_fact_ids 应为空")
            normalized_text = _normalized(text)
            if any(term and term in normalized_text for term in forbidden_terms):
                errors.append(f"第 {idx} 题 discovery/selection 出现目标实体名或别名")
        if intent == "fact" and not fact_ids:
            errors.append(f"第 {idx} 题 fact 题必须绑定 relevant_fact_ids")
        if intent == "fact" and not any(
            term and term in _normalized(text) for term in forbidden_terms
        ):
            errors.append(f"第 {idx} 题 fact 题应直接点名目标实体")
        parsed.append(
            {
                "text": text,
                "intent": intent,
                "split": split,
                "cluster_key": cluster_key,
                "rationale": rationale,
                "relevant_fact_ids": tuple(dict.fromkeys(fact_ids)),
            }
        )

    actual_intents = Counter(item["intent"] for item in parsed)
    actual_splits = Counter(item["split"] for item in parsed)
    if dict(actual_intents) != expected_distribution:
        errors.append(
            f"intent 分布不符：{dict(actual_intents)} != {expected_distribution}"
        )
    if dict(actual_splits) != expected_split_counts:
        errors.append(
            f"split 分布不符：{dict(actual_splits)} != {expected_split_counts}"
        )
    normalized_texts = [_normalized(item["text"]) for item in parsed]
    duplicates = sorted(
        text
        for text, count in Counter(normalized_texts).items()
        if count > 1 and text
    )
    if duplicates:
        errors.append(f"存在重复题：{duplicates[:5]}")

    cluster_splits: dict[str, set[str]] = {}
    for item in parsed:
        cluster_splits.setdefault(_slug(item["cluster_key"]), set()).add(item["split"])
    leaks = sorted(key for key, splits in cluster_splits.items() if len(splits) > 1)
    if leaks:
        errors.append(f"cluster_key 跨 split：{leaks}")

    if errors:
        raise CandidateValidationError(errors)

    counter = Counter()
    result: list[QuestionCandidate] = []
    for item in parsed:
        counter[item["intent"]] += 1
        result.append(
            QuestionCandidate(
                query_id=f"llm_{item['intent']}_{counter[item['intent']]:02d}",
                text=item["text"],
                intent=item["intent"],
                cluster_id=f"llm_{_slug(item['cluster_key'])}",
                split=item["split"],
                metric_role=METRIC_ROLES[item["intent"]],
                relevant_fact_ids=item["relevant_fact_ids"],
                notes=item["rationale"],
            )
        )
    return tuple(result)


def candidate_from_llm_payload(
    payload: Any,
    profile: EntityProfile,
    *,
    created_at: date | None = None,
    checks_extra: dict[str, Any] | None = None,
) -> QuestionSetCandidate:
    queries = validate_llm_queries(payload, profile)
    return QuestionSetCandidate(
        question_set_version=f"{profile.entity_id}-llm-question-set-candidate-v1",
        status="draft_candidate_needs_review",
        entity_id=profile.entity_id,
        created_at=created_at or profile.as_of or date(2026, 12, 19),
        design_basis=profile.profile_version,
        target_platforms=("火山方舟",),
        n=18,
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
    industry: str = "具身智能",
    category: str = "物理 AI 数据引擎",
    target_platforms: tuple[str, ...] = ("火山方舟",),
    created_at: date | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> LLMGenerationResult:
    """调用 ChatModel 生成 18 题。失败时把校验错误反馈给模型重试。"""
    system, user = build_question_prompt(
        profile,
        industry=industry,
        category=category,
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
                created_at=created_at,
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
            messages.append(ChatMessage(role="assistant", content=content[:6000]))
            messages.append(
                ChatMessage(
                    role="user",
                    content=(
                        "上次输出未通过校验："
                        + error_text
                        + "。请修复后重新输出完整的 18 题 JSON，保持所有约束。"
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
        ["模型在最大重试次数内没有返回合法 18 题候选"]
    )


def write_generation_artifacts(
    result: LLMGenerationResult,
    *,
    candidate_path: Path,
    raw_path: Path,
    manifest_path: Path,
    model_name: str,
    api_key_line: int = 1,
) -> None:
    save_question_set_candidate(result.candidate, candidate_path)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(
        json.dumps(
            {
                "prompt_version": PROMPT_VERSION,
                "system_prompt": result.system_prompt,
                "user_prompt": result.user_prompt,
                "attempts": list(result.attempts),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    total_input = sum(
        (item.get("usage") or {}).get("prompt_tokens") or 0
        for item in result.attempts
    )
    total_output = sum(
        (item.get("usage") or {}).get("completion_tokens") or 0
        for item in result.attempts
    )
    input_price, output_price = MODEL_PRICES.get(model_name, (None, None))
    cost = None
    if input_price is not None and output_price is not None:
        cost = str(
            (
                Decimal(total_input) * input_price
                + Decimal(total_output) * output_price
            )
            / Decimal("1000000")
        )
    manifest = {
        "generation_version": "m5.4b-llm-question-set-v1",
        "prompt_version": PROMPT_VERSION,
        "model": model_name,
        "api_key_line": api_key_line,
        "candidate_status": result.candidate.status,
        "attempts": len(result.attempts),
        "valid": True,
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "estimated_cost_cny": cost,
        "pricing_note": "按 DeepSeek 官方 2026-12-16 高峰缓存未命中牌价估算；实际以账单为准",
        "question_set_version": result.candidate.question_set_version,
        "n": result.candidate.n,
        "intent_counts": result.candidate.intent_counts,
        "split_counts": result.candidate.split_counts,
        "checks": result.candidate.checks,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
