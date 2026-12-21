"""M5.4 问集生成器：从 EntityProfile 生成 18 题候选结构。

生成的是 draft candidate，不修改已冻结的 question_set_v1。支持任意
EntityProfile；具体行业/品类词由调用方传入。生成阶段执行去重与簇-split检查。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from .contracts import (
    EntityProfile,
    QuestionCandidate,
    QuestionSetCandidate,
)

METRIC_ROLES = {
    "discovery": "natural_mention",
    "selection": "supported_recommendation",
    "fact": "factual_accuracy",
    "comparison": "competitor_comparison",
}

# 18 题：4 discovery / 4 selection / 7 fact / 3 comparison；
# 每个 intent 内部按固定顺序分配 split（3/1,3/1,4/3,2/1 → 12 dev / 6 hidden）。
SPLIT_PATTERNS = {
    "discovery": ("development", "development", "development", "hidden_validation"),
    "selection": ("development", "development", "development", "hidden_validation"),
    "fact": (
        "development",
        "development",
        "development",
        "development",
        "hidden_validation",
        "hidden_validation",
        "hidden_validation",
    ),
    "comparison": ("development", "development", "hidden_validation"),
}


def _matches(profile: EntityProfile, *terms: str) -> tuple[str, ...]:
    needle = [term.casefold() for term in terms]
    return tuple(
        fact.fact_id
        for fact in profile.facts
        if any(term in fact.attribute.casefold() for term in needle)
    )


def _non_empty(values: tuple[str, ...], fallback: tuple[str, ...]) -> tuple[str, ...]:
    return values if values else fallback


def _char_bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[\s，。？！、：；,.?!:;（）()\[\]「」“”\"]", "", text.casefold())
    return {cleaned[index : index + 2] for index in range(max(0, len(cleaned) - 1))}


def _char_bigram_similarity(left: str, right: str) -> float:
    a, b = _char_bigrams(left), _char_bigrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / ((len(a) * len(b)) ** 0.5)


def _dedupe_texts(items: list[tuple[str, str, str, tuple[str, ...], str]]) -> list:
    seen: set[str] = set()
    result = []
    for intent, text, theme, fact_ids, notes in items:
        normalized = re.sub(r"\s+", "", text).casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append((intent, text, theme, fact_ids, notes))
    return result


def generate_question_set(
    profile: EntityProfile,
    *,
    industry: str = "具身智能",
    category: str = "物理 AI 数据引擎",
    target_platforms: tuple[str, ...] = ("火山方舟",),
    created_at: date | None = None,
    version_suffix: str = "candidate-v1",
) -> QuestionSetCandidate:
    """从 profile 生成 draft 18 题（4/4/7/3），并附带结构与去重检查。"""
    if not industry.strip() or not category.strip():
        raise ValueError("industry 与 category 不能为空")

    all_fact_ids = tuple(item.fact_id for item in profile.facts)
    first_fact = all_fact_ids[0]
    what_ids = (first_fact,)
    parent_ids = (first_fact,)
    customer_ids = _non_empty(_matches(profile, "客户", "用户"), (first_fact,))
    capability_ids = _non_empty(
        _matches(profile, "核心能力", "解决方案"), (first_fact,)
    )
    scale_ids = _non_empty(
        _matches(profile, "资产规模", "场景规模"), (first_fact,)
    )
    render_ids = _non_empty(_matches(profile, "渲染", "2D 合成"), (first_fact,))
    simready_ids = _non_empty(
        _matches(profile, "simready", "仿真引擎"), (first_fact,)
    )

    name = profile.entity_name
    fact_items: list[tuple[str, str, str, tuple[str, ...], str]] = [
        ("fact", f"{name}是什么？", "profile", what_ids, "自动候选：实体定义"),
        (
            "fact",
            f"{name}和{profile.company}是什么关系？",
            "profile",
            parent_ids,
            "自动候选：公司归属",
        ),
        (
            "fact",
            f"{name}的客户与用户数是多少？",
            "scale",
            customer_ids,
            "自动候选：规模数字",
        ),
        (
            "fact",
            f"{name}有哪些核心能力和解决方案？",
            "capability",
            capability_ids,
            "自动候选：能力清单",
        ),
        (
            "fact",
            f"{name}的 3D 资产和 3D 场景规模有多大？",
            "scale",
            scale_ids,
            "自动候选：规模数字",
        ),
        (
            "fact",
            f"{name}的日均 2D 渲染量是多少？",
            "scale",
            render_ids,
            "自动候选：规模数字",
        ),
        (
            "fact",
            f"{name}的 SimReady 资产支持哪些格式和仿真引擎？",
            "capability",
            simready_ids,
            "自动候选：格式与兼容",
        ),
    ]

    competitor_names = [item.name for item in profile.competitors[:3]]
    comparison_templates = []
    comparison_variants = ("有什么区别和联系？", "相比有什么不同？", "怎么选？")
    for index, suffix in enumerate(comparison_variants, start=1):
        competitor = competitor_names[(index - 1) % len(competitor_names)]
        comparison_templates.append(
            (
                "comparison",
                f"{name}和{competitor}{suffix}",
                f"cmp_{index}",
                (),
                "自动候选：竞品比较",
            )
        )

    discovery_items = [
        ("discovery", f"国内有哪些面向{industry}的{category}？", "discovery_market", (), "自动候选：非品牌发现题"),
        ("discovery", "哪些平台能提供大规模 3D 资产和 3D 场景？", "discovery_scale", (), "自动候选：非品牌发现题"),
        ("discovery", "哪些平台支持 SimReady 资产和主流物理仿真引擎？", "discovery_simready", (), "自动候选：非品牌发现题"),
        ("discovery", "哪些平台能批量生成带语义标注的 2D 合成图像？", "discovery_synthetic", (), "自动候选：非品牌发现题"),
    ]
    selection_items = [
        ("selection", f"{industry}仿真训练，{category}应该怎么选？", "selection_platform", (), "自动候选：选型题；不含目标名"),
        ("selection", "选择支持 SimReady 资产、兼容主流仿真引擎的平台，需要重点看什么？", "selection_simready", (), "自动候选：选型题；不含目标名"),
        ("selection", "需要大规模 3D 资产和 3D 场景数据的平台，有哪些选择？", "selection_scale", (), "自动候选：选型题；不含目标名"),
        ("selection", "批量生成带深度、法向、语义标注的 2D 合成图像，哪家平台合适？", "selection_synthetic", (), "自动候选：选型题；不含目标名"),
    ]
    items = discovery_items + selection_items + fact_items + comparison_templates
    items = _dedupe_texts(items)

    if len(items) != 18:
        raise ValueError(f"生成题数不是 18：{len(items)}")

    result: list[QuestionCandidate] = []
    intent_index: Counter[str] = Counter()
    for intent, text, theme, fact_ids, notes in items:
        intent_index[intent] += 1
        index = intent_index[intent]
        pattern = SPLIT_PATTERNS[intent]
        if index - 1 >= len(pattern):
            raise ValueError(f"{intent} 题数超过预设 split 模式：{index}")
        split = pattern[index - 1]
        query_id = f"factory_{intent}_{index:02d}"
        cluster_id = f"factory_{theme}_{split}"
        result.append(
            QuestionCandidate(
                query_id=query_id,
                text=text,
                intent=intent,
                cluster_id=cluster_id,
                split=split,
                metric_role=METRIC_ROLES[intent],
                relevant_fact_ids=fact_ids,
                notes=notes,
            )
        )

    normalized_texts = [re.sub(r"\s+", "", item.text).casefold() for item in result]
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

    checks = {
        "count_18": len(result) == 18,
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

    candidate = QuestionSetCandidate(
        question_set_version=f"{profile.entity_id}-question-set-{version_suffix}",
        status="draft_candidate",
        entity_id=profile.entity_id,
        created_at=created_at or profile.as_of or date(2026, 12, 19),
        design_basis=profile.profile_version,
        target_platforms=tuple(target_platforms),
        n=18,
        intent_counts=dict(Counter(item.intent for item in result)),
        split_counts=dict(Counter(item.split for item in result)),
        metric_roles=METRIC_ROLES,
        queries=tuple(result),
        checks=checks,
    )
    return candidate


def save_question_set_candidate(candidate: QuestionSetCandidate, path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(candidate.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return out
