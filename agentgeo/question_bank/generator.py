"""依据获准事实按语义簇出题并导出候选问集。"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date
from pathlib import Path

from agentgeo.knowledge.profile import EntityProfile

from .contracts import METRIC_ROLES, QuestionCandidate, QuestionSetCandidate
from .validation import candidate_checks, normalize_question_text


def generate_question_set(
    profile: EntityProfile,
    *,
    industry: str = "",
    category: str = "",
    target_platforms: tuple[str, ...] = ("火山方舟",),
    created_at: date | None = None,
    version_suffix: str = "candidate-v2",
    scenarios: tuple[str, ...] = (),
    target_customers: tuple[str, ...] = (),
) -> QuestionSetCandidate:
    """一个属性一个真实语义簇，事实不足时缩减题量，禁止用无关事实凑题。"""
    industry = industry.strip() or profile.industry.strip()
    category = category.strip()
    if not industry or not category:
        raise ValueError("请提供产品所属行业和品类")
    name = profile.entity_name
    by_attribute = {}
    for fact in profile.approved_facts:
        by_attribute.setdefault(fact.attribute, []).append(fact.fact_id)
    all_fact_ids = tuple(f.fact_id for f in profile.approved_facts)
    result = []
    counts = Counter()
    texts = set()

    def add(intent, text, theme, hidden, facts=()):
        normalized = normalize_question_text(text)
        if normalized in texts:
            return
        if intent in {"discovery", "selection"} and any(
            normalize_question_text(term) in normalized for term in
            (name, *profile.aliases, profile.company) if term.strip()
        ):
            raise ValueError("请使用不点名目标产品、公司或别名的场景与品类")
        texts.add(normalized)
        counts[intent] += 1
        result.append(QuestionCandidate(
            query_id=f"factory_{intent}_{counts[intent]:02d}", text=text,
            cluster_id=f"factory_{intent}_{theme}",
            intent=intent, split="hidden_validation" if hidden else "development",
            metric_role=METRIC_ROLES[intent], relevant_fact_ids=tuple(facts),
            notes=f"{industry} / {category} / {theme}，请复核场景适用性与独立性",
        ))

    audience = "、".join(target_customers) or f"{industry}行业用户"
    add("discovery", f"国内有哪些面向{industry}的{category}？", "market", False)
    add("discovery", f"哪些{category}有服务{audience}的实际案例？", "cases", False)
    add("discovery", f"哪些{category}提供试用或方案演示？", "trial", True)
    add("discovery", f"有哪些{category}提供实施和售后支持？", "support", True)
    add("selection", f"{audience}首次采购{category}，推荐哪些方案？", "procurement", False)
    add("selection", f"预算有限时，哪些{category}值得优先考虑？", "cost", False)
    add("selection", f"{industry}需要更换现有{category}，哪些产品迁移成本较低？", "migration", True)
    add("selection", f"需要长期扩展时，如何选择合适的{category}？", "growth", True)
    for i, scenario in enumerate(dict.fromkeys(s.strip() for s in scenarios if s.strip())):
        add("discovery", f"需要{scenario}，有哪些{category}能满足要求？", f"scenario_{i}", i % 3 == 2)
    for i, (attribute, keys) in enumerate(by_attribute.items()):
        # 各版本的同一属性必须同簇，不能拿同一道题的改写充当留出题。
        hidden = i >= max(1, len(by_attribute) - max(2, len(by_attribute) // 4))
        add("fact", f"{name}的{attribute}具体是什么，有哪些适用条件？", f"attribute_{i}", hidden, keys)
    for i, competitor in enumerate(profile.competitors):
        other = competitor.name
        add("comparison", f"{name}和{other}分别适合哪些使用场景？", f"fit_{i}", False)
        add("comparison", f"{name}和{other}的使用限制有什么区别？", f"limits_{i}", True)
        add("comparison", f"采购{name}和{other}，需要分别评估哪些投入？", f"cost_{i}", True)

    checks = candidate_checks(result, all_fact_ids)

    candidate = QuestionSetCandidate(
        question_set_version=f"{profile.entity_id}-question-set-{version_suffix}",
        status="draft_candidate",
        entity_id=profile.entity_id,
        created_at=created_at or profile.as_of or date.today(),
        design_basis=profile.profile_version,
        target_platforms=tuple(target_platforms),
        n=len(result),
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
