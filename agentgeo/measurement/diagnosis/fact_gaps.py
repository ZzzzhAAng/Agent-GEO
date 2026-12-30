"""对照已批准事实判定断言冲突、来源冲突和事实遗漏。"""
from __future__ import annotations

from typing import Sequence

from agentgeo.core import Fact
from agentgeo.knowledge import EntityCatalog, EntityOptimizationTask, IntentType

from ..evidence.claim_checks import ClaimCheck, check_target_claims
from ..evidence.fact_binding import missing_qualifiers
from ..evidence.observation import ObservedAnswer, ObservedClaim, claim_is_grounded
from ..retrieval import FrozenCorpus, RetrievalResult, SupportOccurrence, find_fact_occurrences
from .contracts import EntityGap, GapCategory
from .evidence import build_gap
from .retrieval_gaps import retrieval_gap


def _normalized(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _fact_scope(approved: Sequence[Fact], relevant_fact_ids: Sequence[str]) -> tuple[Fact, ...]:
    eligible = {fact.fact_id: fact for fact in approved}
    identifiers = tuple(dict.fromkeys(relevant_fact_ids))
    if not identifiers:
        return ()
    unknown = set(identifiers) - set(eligible)
    if unknown:
        raise ValueError(
            "诊断只接受任务基准日已批准公开的事实："
            + ", ".join(sorted(unknown))
        )
    return tuple(eligible[fact_id] for fact_id in identifiers)


def _review_gaps(
    answer: ObservedAnswer, checks: Sequence[ClaimCheck], catalog: EntityCatalog,
    review_threshold: float, reasons: list[str],
) -> list[EntityGap]:
    gaps = []
    unresolved = {check.claim.claim_id for check in checks if not check.fact_ids}
    unreliable = [c for c in answer.claims if c.claim_id in unresolved or c.requires_review
                  or c.confidence < review_threshold or not claim_is_grounded(c, catalog)]
    if unreliable:
        gaps.append(build_gap(
            answer=answer, category=GapCategory.CLAIM_REVIEW, claims=unreliable,
            observation="断言主体、限定条件、置信度或原文位置待核对。",
            hypothesis="可能发生抽取错误，不能据此归因或判定遗漏。",
            verification_method="逐句核对引文中的产品、版本、肯否和适用条件。",
            confidence=0.3, requires_review=True, actionable=False,
        ))
    # 名称/别名歧义先单列，避免把错误主体的断言用来解释目标事实。
    for claim in answer.claims:
        if len(claim.subject_candidate_entity_ids) > 1:
            reasons.append(f"ambiguous_subject:{claim.claim_id}")
            gaps.append(
                build_gap(
                    answer=answer,
                    category=GapCategory.ENTITY_CONFUSION,
                    observation=(
                        f"主体“{claim.subject_text}”匹配多个实体："
                        + "、".join(claim.subject_candidate_entity_ids)
                    ),
                    hypothesis="回答可能把同名实体或产品的信息混用。",
                    verification_method=(
                        "按原答上下文、产品版本和引用来源确认主体，再决定是否归并名称或补消歧信息。"
                    ),
                    confidence=0.55,
                    requires_review=True,
                    actionable=False,
                    claims=[claim],
                )
            )
    return gaps


def _source_conflict(
    answer: ObservedAnswer, fact: Fact, claims: Sequence[ObservedClaim], negative: Sequence[SupportOccurrence],
) -> EntityGap:
    chunk_ids = {item.chunk.chunk_id for item in negative}
    problem = ("存在肯否或数值单位冲突" if any(item.numeric_conflict for item in negative)
               else "原值存在否定表述")
    return build_gap(
        answer=answer,
        category=GapCategory.SOURCE_CONFLICT,
        observation=(
            f"公开语料中对同一批准事实{problem}，"
            f"涉及 {len(chunk_ids)} 个分块。"
        ),
        hypothesis=(
            "回答可能依据了与批准事实不一致的公开来源，"
            "或该来源仍保留了过期/错误表述。"
        ),
        verification_method=(
            "确认来源资产版本、编辑权和生效时间，再以批准事实复核；"
            "保留矛盾证据，不直接改写不可控来源。"
        ),
        confidence=0.82,
        requires_review=False,
        actionable=True,
        facts=[fact],
        claims=claims,
        chunks=negative,
    )


def _claim_gap(
    *, answer: ObservedAnswer, fact: Fact, related: Sequence[ClaimCheck], catalog: EntityCatalog,
    natural: bool, source_conflict: bool, review_threshold: float, reasons: list[str],
) -> EntityGap | None:
    supports = [c.claim for c in related if c.verdict == "support"]
    contradictions = [c.claim for c in related if c.verdict == "conflict"]
    uncertain = [c.claim for c in related if c.verdict == "review"]
    if contradictions and supports:
        reasons.append(f"conflicting_claims:{fact.fact_id}")
        return build_gap(
            answer=answer,
            category=GapCategory.UNKNOWN,
            observation="同一事实在回答中同时出现肯定和冲突断言。",
            hypothesis="回答内部存在自相矛盾，无法据此判断单一误读路径。",
            verification_method="人工核对原答上下文和引用来源后再定性。",
            confidence=0.45,
            requires_review=True,
            actionable=False,
            facts=[fact],
            claims=[*supports, *contradictions],
        )
    if contradictions:
        low_confidence = any(
            claim.confidence < review_threshold
            or claim.requires_review
            for claim in contradictions
        )
        reason = "断言与批准事实相反"
        if any(missing_qualifiers(claim.quote, fact, catalog) for claim in contradictions):
            reason = "断言省略或扩大了批准事实的版本/条件范围"
        return build_gap(
            answer=answer,
            category=GapCategory.FACT_ERROR,
            observation=(
                f"{reason}；原答引文："
                + "；".join(claim.quote for claim in contradictions)
            ),
            hypothesis=(
                "外部检索过程未知，回答可能缺少适用条件。" if natural else
                "回答可能误读了检索片段，或缺少限定条件；"
                "需在独立核验后由后续规划决定修正来源。"
            ),
            verification_method=(
                "核对原答、可见引文与批准事实，不能推断外部检索过程。" if natural else
                "核对原答、实际检索片段和来源版本；仅以批准事实纠正错误表述。"
            ),
            confidence=min(
                0.95,
                min(claim.confidence for claim in contradictions),
            ),
            requires_review=low_confidence,
            actionable=not low_confidence and not source_conflict,
            facts=[fact],
            claims=contradictions,
        )
    if uncertain:
        return build_gap(
            answer=answer,
            category=GapCategory.UNKNOWN,
            observation="原答存在相关断言，但无法与批准事实可靠对齐。",
            hypothesis="可能是同义表达、版本歧义或提取置信度不足。",
            verification_method="人工核对断言主体、属性和限定条件，必要时重新提取。",
            confidence=min(claim.confidence for claim in uncertain),
            requires_review=True,
            actionable=False,
            facts=[fact],
            claims=uncertain,
        )
    return None


def _natural_omission(answer: ObservedAnswer, fact: Fact) -> EntityGap:
    # 本地资产可用于核对信息，无法证明服务商的检索排名或上下文。
    return build_gap(
        answer=answer, category=GapCategory.FACT_OMISSION, facts=[fact],
        observation="自然回答中未能定位该事实对应的断言。",
        hypothesis="可能是遗漏、同义表达或断言抽取不完整，外部检索过程未知。",
        verification_method="人工对照问题、原答与权威事实，核对回答是否应包含该项。",
        confidence=0.5, requires_review=True, actionable=False,
    )


def fact_gaps(
    *, task: EntityOptimizationTask, answer: ObservedAnswer, corpus: FrozenCorpus,
    retrieval: RetrievalResult | None, relevant_fact_ids: Sequence[str], target_entity_id: str | None,
    intent: IntentType, review_threshold: float,
) -> tuple[list[EntityGap], list[str]]:
    natural = retrieval is None
    approved = task.facts_for_generation()
    expected = _fact_scope(approved, relevant_fact_ids)
    catalog = task.snapshot.catalog
    mention_only = natural and answer.extractor_version == "mention-only-v1"
    reasons: list[str] = []
    if mention_only and intent in {IntentType.FACT, IntentType.COMPARISON}:
        reasons.append("claims_not_evaluated")
    # 题目范围只限定遗漏判断。对回答主动提出的事实，使用同一产品全部有效公开事实。
    eligible = () if mention_only else approved
    targets = (target_entity_id,) if target_entity_id else tuple(dict.fromkeys(f.entity_id for f in expected))
    checks = tuple(check for target in targets for check in
                   check_target_claims(answer, catalog, target, eligible, review_threshold))
    referenced = {key for check in checks for key in check.fact_ids} | set(relevant_fact_ids)
    facts = tuple(f for f in eligible if f.fact_id in referenced)
    gaps = _review_gaps(answer, checks, catalog, review_threshold, reasons)
    for fact in facts:
        related = [check for check in checks if fact.fact_id in check.fact_ids]
        if not related and any(check.verdict == "review" and (
            not check.claim.attribute or _normalized(check.claim.attribute) == _normalized(fact.attribute)
        ) for check in checks):
            # 仅阻止正在复核的同一属性被判为遗漏。
            continue
        occurrences = find_fact_occurrences(corpus, fact, task.snapshot)
        negative = [item for item in occurrences if item.conflicting]
        if negative:
            gaps.append(_source_conflict(answer, fact, [c.claim for c in related], negative))
        if related:
            gap = _claim_gap(
                answer=answer, fact=fact, related=related, catalog=catalog, natural=natural,
                source_conflict=bool(negative), review_threshold=review_threshold, reasons=reasons,
            )
            if gap:
                gaps.append(gap)
        elif not negative:
            if retrieval is not None:
                gaps.append(retrieval_gap(
                    task=task, answer=answer, intent=intent, fact=fact,
                    occurrences=occurrences, retrieval=retrieval,
                ))
            elif intent in {IntentType.FACT, IntentType.COMPARISON}:
                gaps.append(_natural_omission(answer, fact))
    return gaps, reasons
