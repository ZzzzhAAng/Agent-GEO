"""规则和模型出题共用的文本、配额、分组和事实引用校验。"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from agentgeo.knowledge.profile import EntityProfile

from .contracts import METRIC_ROLES, QuestionCandidate


DEFAULT_DISTRIBUTION = {
    "discovery": 4,
    "selection": 4,
    "fact": 7,
    "comparison": 3,
}
DEFAULT_SPLIT_COUNTS = {"development": 12, "hidden_validation": 6}


class CandidateValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("LLM 候选问集未通过校验：" + "；".join(errors[:20]))


def normalize_question_text(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def validate_quotas(distribution, splits):
    intents = DEFAULT_DISTRIBUTION if distribution is None else distribution
    groups = DEFAULT_SPLIT_COUNTS if splits is None else splits
    if (not isinstance(intents, dict) or not isinstance(groups, dict)
            or not intents or set(intents) - set(METRIC_ROLES)
            or set(groups) != {"development", "hidden_validation"}
            or any(type(n) is not int or n < 1 for n in (*intents.values(), *groups.values()))
            or sum(intents.values()) != sum(groups.values())):
        raise ValueError("请提供总数相同的有效意图配额和开发、留出题配额")
    return intents, groups


def _char_bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[\s，。？！、：；,.?!:;（）()\[\]「」“”\"]", "", text.casefold())
    return {cleaned[index : index + 2] for index in range(max(0, len(cleaned) - 1))}


def _char_bigram_similarity(left: str, right: str) -> float:
    a, b = _char_bigrams(left), _char_bigrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / ((len(a) * len(b)) ** 0.5)


def candidate_checks(result: list[QuestionCandidate], all_fact_ids: tuple[str, ...]) -> dict[str, Any]:
    """汇总规则出题的跨组相似度、重复项与事实引用，供人工审核。"""
    counts = Counter(item.intent for item in result)
    normalized_texts = [normalize_question_text(item.text) for item in result]
    duplicate_texts = sorted({text for text, count in Counter(normalized_texts).items() if count > 1})
    duplicate_query_ids = [
        query_id for query_id, count in Counter(item.query_id for item in result).items() if count > 1
    ]
    known_fact_ids = set(all_fact_ids)
    unknown_fact_ids = sorted(
        {fact_id for item in result for fact_id in item.relevant_fact_ids} - known_fact_ids
    )

    cluster_splits: dict[str, set[str]] = {}
    for item in result:
        cluster_splits.setdefault(item.cluster_id, set()).add(item.split)
    cluster_leak = sorted(cid for cid, splits in cluster_splits.items() if len(splits) > 1)

    cross_similarities = [
        _char_bigram_similarity(left.text, right.text)
        for i, left in enumerate(result)
        for right in result[i + 1 :]
        if left.split != right.split
    ]
    max_cross = max(cross_similarities, default=0.0)

    return {
        "hidden_clusters": {
            i: len({q.cluster_id for q in result if q.intent == i and q.split == "hidden_validation"})
            for i in counts
        },
        "intent_counts": dict(Counter(item.intent for item in result)),
        "split_counts": dict(Counter(item.split for item in result)),
        "duplicate_texts": duplicate_texts,
        "duplicate_query_ids": duplicate_query_ids,
        "unknown_fact_ids": unknown_fact_ids,
        "cross_split_cluster_leaks": cluster_leak,
        "max_cross_split_char_bigram_similarity": round(max_cross, 4),
        "semantic_separation_threshold": 0.3,
        "semantic_separation_warning": max_cross > 0.3,
        "candidate_only": True,
    }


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
    expected_distribution, expected_split_counts = validate_quotas(expected_distribution, expected_split_counts)
    if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
        raise CandidateValidationError(["顶层必须是形如 {\"queries\": [...]} 的对象"])

    raw_queries = payload["queries"]
    errors: list[str] = []
    if len(raw_queries) != sum(expected_distribution.values()):
        errors.append(f"queries 数应为 {sum(expected_distribution.values())}，实际 {len(raw_queries)}")

    known_facts = {fact.fact_id for fact in profile.approved_facts}
    forbidden_terms = tuple(
        normalize_question_text(term)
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
            normalized_text = normalize_question_text(text)
            if (any(term and term in normalized_text for term in forbidden_terms)
                    or normalize_question_text(profile.company) in normalized_text
                    or (profile.website and profile.website.split("/")[2].casefold() in normalized_text)):
                errors.append(f"第 {idx} 题 discovery/selection 出现目标实体名或别名")
        if intent == "comparison" and not any(
            normalize_question_text(name) in normalize_question_text(text) for peer in profile.competitors
            for name in (peer.name, *peer.aliases) if name.strip()
        ):
            errors.append(f"第 {idx} 题 comparison 未点名档案中的竞品")
        if intent == "fact" and not fact_ids:
            errors.append(f"第 {idx} 题 fact 题必须绑定 relevant_fact_ids")
        if intent == "fact" and not any(
            term and term in normalize_question_text(text) for term in forbidden_terms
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
    normalized_texts = [normalize_question_text(item["text"]) for item in parsed]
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
