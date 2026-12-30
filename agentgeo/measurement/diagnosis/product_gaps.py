"""识别产品提及、推荐及同一场景下的其他产品。"""
from __future__ import annotations

import re

from agentgeo.core import Fact
from agentgeo.knowledge import EntityKind, EntityOptimizationTask, IntentType
from agentgeo.knowledge.resolution import assertion_subjects, target_mention

from ..evidence.observation import ObservedAnswer
from ..retrieval import RetrievalHit
from .contracts import EntityGap, GapCategory, GapEvidence
from .evidence import build_gap


def _related_entities(
    task: EntityOptimizationTask, start_id: str
) -> set[str]:
    adjacency: dict[str, set[str]] = {}
    for relation in task.snapshot.catalog.relations:
        adjacency.setdefault(relation.source_id, set()).add(relation.target_id)
        adjacency.setdefault(relation.target_id, set()).add(relation.source_id)
    visited = {start_id}
    pending = [start_id]
    while pending:
        current = pending.pop()
        for neighbour in adjacency.get(current, ()):
            if neighbour not in visited:
                visited.add(neighbour)
                pending.append(neighbour)
    return visited


def product_gaps(
    task: EntityOptimizationTask, answer: ObservedAnswer, target: str | None, intent: IntentType,
) -> list[EntityGap]:
    if not target or intent not in {IntentType.DISCOVERY, IntentType.SELECTION}:
        return []
    catalog = task.snapshot.catalog
    text = answer.answer_text
    mentioned = target_mention(text, catalog, target)
    if mentioned is None:
        category = GapCategory.ENTITY_CONFUSION
        observation = "原答仅出现未消歧名称，无法确认是否为目标产品。"
    elif not mentioned:
        category = GapCategory.PRODUCT_NOT_MENTIONED
        observation = "回答没有明确提及目标产品。"
    elif intent == IntentType.SELECTION:
        # 推荐词与目标必须在同一分句。此处只做初筛，不判定推荐依据成立。
        positive = any(
            assertion_subjects(clause, catalog) == {target}
            and re.search(r"推荐|建议选择|首选|优先考虑|适合", clause)
            and not re.search(r"不|未|避免|谨慎|排除|慎选|无须", clause)
            for clause in re.split(r"[，,。！？!?；;\n]|但是|而是|不过", text)
        )
        category = (GapCategory.RECOMMENDATION_UNVERIFIED if positive
                    else GapCategory.RECOMMENDATION_MISSING)
        observation = ("找到推荐表述，推荐理由和引用支持关系待核实。" if positive
                       else "提及了目标产品，未识别出明确指向该产品的正面推荐。")
    else:
        return []
    evidence = [GapEvidence(kind="answer_span", ref_id=answer.answer_id, start=0, end=len(text), excerpt=text)]
    gaps = [build_gap(
        answer=answer, category=category, observation=observation,
        hypothesis="产品与用户场景的匹配度、可核验证据或名称识别可能影响结果。",
        verification_method="复核场景适用性、竞品和明确指向产品的推荐理由，核对来源后再决定是否行动。",
        confidence=0.8 if mentioned is False else 0.5, requires_review=True, actionable=False,
        extra_evidence=evidence,
    )]
    if category in {GapCategory.PRODUCT_NOT_MENTIONED, GapCategory.RECOMMENDATION_MISSING}:
        related = _related_entities(task, target)
        alternatives = [e.canonical_name for e in catalog.entities if e.kind == EntityKind.PRODUCT
                        and e.entity_id not in related and target_mention(text, catalog, e.entity_id)]
        if alternatives:
            gaps.append(build_gap(
                answer=answer, category=GapCategory.COMPETITOR_DIFFERENCE,
                observation="同一回答提及其他产品：" + "、".join(alternatives),
                hypothesis="其他产品可能在此场景下获得更多关注，提及本身不能证明竞争优势。",
                verification_method="对照产品适用条件、竞品范围与推荐原文，区分同公司其他产品。",
                confidence=0.6, requires_review=True, actionable=False, extra_evidence=evidence,
            ))
    return gaps


def scenario_gap(
    task: EntityOptimizationTask, answer: ObservedAnswer, fact: Fact, hit: RetrievalHit,
    extra_evidence: list[GapEvidence],
) -> EntityGap:
    """已见证据却未形成目标断言时，分别记录场景差异或竞品线索。"""
    component = _related_entities(task, fact.entity_id)
    competitor_claims = []
    for claim in answer.claims:
        subject_id = claim.subject_entity_id
        if subject_id is None or subject_id in component:
            continue
        try:
            subject = task.snapshot.entity(subject_id)
        except KeyError:
            continue
        if subject.kind == EntityKind.PRODUCT:
            competitor_claims.append(claim)
    if competitor_claims:
        category = GapCategory.COMPETITOR_DIFFERENCE
        observation_text = (
            "目标产品的批准事实及证据已进入可见上下文，"
            "但原答主要在描述其他产品，未形成目标产品的对应断言。"
        )
        hypothesis = (
            "可能是场景适配或选型呈现差异，也可能是回答质量/引用偏差；"
            "不能直接改写内容。"
        )
        verification = (
            "对照问题场景、目标事实和竞品回答，核实目标是否满足条件后再决定行动。"
        )
        confidence = 0.6
    else:
        category = GapCategory.SCENARIO_DIFFERENCE
        observation_text = (
            "目标事实在可见上下文中，但回答未提及目标，"
            "未形成可从原答核验的场景关联。"
        )
        hypothesis = (
            "可能是场景关联不足、回答重心偏移，或缺少适合该问题的证据表达；"
            "需语义复核。"
        )
        verification = (
            "核对问题场景与目标事实的适用条件，必要时应另做语义标注而非直接改稿。"
        )
        confidence = 0.5
    return build_gap(
        answer=answer, category=category, observation=observation_text,
        hypothesis=hypothesis, verification_method=verification, confidence=confidence,
        requires_review=True, actionable=False, facts=[fact], claims=competitor_claims,
        retrieval_hits=[hit], extra_evidence=extra_evidence,
    )
