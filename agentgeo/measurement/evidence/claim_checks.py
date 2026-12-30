"""诊断与自然观察共用逐条断言核对。只统计能与原文、主体、范围同时对齐的断言。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from agentgeo.core import Fact
from agentgeo.knowledge import EntityCatalog
from agentgeo.knowledge.resolution import assertion_subjects

from .fact_binding import bind_fact, contains_fact_value, missing_qualifiers
from .observation import ClaimPolarity, ClaimQuantifier, ObservedAnswer, ObservedClaim, claim_is_grounded


@dataclass(frozen=True)
class ClaimCheck:
    claim: ObservedClaim
    fact_ids: tuple[str, ...]
    verdict: Literal["support", "conflict", "review"]


def _matches(claim: ObservedClaim, fact: Fact, catalog: EntityCatalog) -> bool:
    if claim.attribute and claim.attribute.casefold().strip() != fact.attribute.casefold().strip():
        return False
    if fact.applies_to_version and claim.version_text:
        if claim.version_entity_id:
            return catalog.entity(claim.version_entity_id).matches(fact.applies_to_version)
        return fact.applies_to_version.casefold() == claim.version_text.casefold()
    return True


def _verdict(claim: ObservedClaim, fact: Fact, catalog: EntityCatalog, answer_text: str) -> str:
    if claim.polarity == ClaimPolarity.UNCERTAIN:
        return "review"
    if not contains_fact_value(claim.assertion, fact) or not contains_fact_value(claim.quote, fact):
        return "review"
    if missing_qualifiers(claim.quote, fact, catalog):
        if (claim.quantifier == ClaimQuantifier.ALL
                and re.search(r"所有|全部|全版本|任何版本|均|都", claim.quote)):
            return "conflict"
        return "review"
    statuses = {m.status for m in bind_fact(claim.quote, fact, catalog, (fact.entity_id,))}
    if len(statuses) != 1 or not statuses <= {"support", "conflict"}:
        return "review"
    if claim.quote != answer_text:
        # 抽取器可能恰好在否认或限定短语之前截断。只复核该摘录覆盖的原文位置。
        original = {m.status for m in bind_fact(answer_text, fact, catalog, (fact.entity_id,))
                    if claim.start <= m.start and m.end <= claim.end}
        if original != statuses:
            return "review"
    result = statuses.pop()
    # 抽取器的肯否判断与引文矛盾时不能据此计分或改稿。
    negated = (result == "conflict") != fact.display_value.startswith("不支持")
    if negated != (claim.polarity == ClaimPolarity.NEGATED):
        return "review"
    return result


def check_target_claims(
    answer: ObservedAnswer, catalog: EntityCatalog, target: str, facts: tuple[Fact, ...],
    threshold: float = 0.75,
) -> tuple[ClaimCheck, ...]:
    """每条目标断言只产生一次判定，不能用题目预期答案替代实际断言。"""
    checks = []
    seen = set()
    for claim in answer.claims:
        if (target != claim.subject_entity_id and target not in claim.subject_candidate_entity_ids
                and target not in assertion_subjects(claim.quote, catalog)):
            continue
        if claim.requires_review or claim.confidence < threshold or not claim_is_grounded(claim, catalog):
            checks.append(ClaimCheck(claim, (), "review"))
            continue
        candidates = [f for f in facts if f.entity_id == target and _matches(claim, f, catalog)]
        matched = [(f.fact_id, _verdict(claim, f, catalog, answer.answer_text)) for f in candidates]
        decisive = [(key, v) for key, v in matched if v != "review"]
        if decisive and len({v for _, v in decisive}) == 1:
            # 模型可能重复输出同一段断言。按原答位置和对齐的事实去重，保留不同属性。
            ids = tuple(k for k, _ in decisive)
            identity = (claim.start, claim.end, ids)
            if identity not in seen:
                checks.append(ClaimCheck(claim, ids, decisive[0][1]))
                seen.add(identity)
        else:
            ids = tuple(k for k, _ in matched) if claim.attribute else ()
            checks.append(ClaimCheck(claim, ids, "review"))
    return tuple(checks)
