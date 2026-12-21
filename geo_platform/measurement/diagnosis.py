"""实体信息差距诊断。

诊断把“观测到的回答/语料事实”与“原因假设”和“验证方法”分开保存。
确定性规则只做可复核的证据归因；证据不足或需要语义判断时输出 unknown
或转人工核验，不把未检索、截断和误读混为一类。
"""
from __future__ import annotations

from enum import Enum
from typing import Sequence, Self

from pydantic import Field, model_validator

from geo_platform.core import ContractModel, Fact, SampleStatus, sha256_text
from geo_platform.knowledge import EntityKind, EntityOptimizationTask, IntentType

from .observation import ClaimPolarity, ClaimQuantifier, ObservedAnswer, ObservedClaim
from .retrieval import (
    FrozenCorpus,
    RetrievalHit,
    RetrievalResult,
    find_value_occurrences,
    value_has_negated_occurrence,
)


class GapCategory(str, Enum):
    ENTITY_CONFUSION = "entity_confusion"
    FACT_OMISSION = "fact_omission"
    FACT_ERROR = "fact_error"
    SCENARIO_DIFFERENCE = "scenario_difference"
    COMPETITOR_DIFFERENCE = "competitor_difference"
    SOURCE_CONFLICT = "source_conflict"
    RETRIEVAL_OMISSION = "retrieval_omission"
    CONTEXT_TRUNCATION = "context_truncation"
    UNKNOWN = "unknown"


class GapEvidenceKind(str, Enum):
    AUTHORITATIVE_FACT = "authoritative_fact"
    ANSWER_SPAN = "answer_span"
    ASSET_CHUNK = "asset_chunk"
    RETRIEVED_SNIPPET = "retrieved_snippet"


class GapEvidence(ContractModel):
    kind: GapEvidenceKind
    ref_id: str = Field(min_length=1)
    asset_id: str | None = None
    asset_version_id: str | None = None
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    rank: int | None = Field(default=None, ge=1)
    excerpt: str = ""

    @model_validator(mode="after")
    def _validate_span(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("证据区间必须同时提供开始和结束位置")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("证据结束位置必须晚于开始位置")
        return self


class EntityGap(ContractModel):
    gap_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    answer_id: str = Field(min_length=1)
    category: GapCategory
    fact_ids: tuple[str, ...] = ()
    claim_ids: tuple[str, ...] = ()
    chunk_ids: tuple[str, ...] = ()
    observation: str = Field(min_length=1)
    causal_hypothesis: str = Field(min_length=1)
    verification_method: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    requires_human_review: bool
    actionable: bool
    evidence: tuple[GapEvidence, ...] = ()

    @model_validator(mode="after")
    def _validate_gap(self) -> Self:
        if self.actionable and self.requires_human_review:
            raise ValueError("待人工复核的差距不能直接标记为可行动")
        if self.actionable and self.category in {
            GapCategory.ENTITY_CONFUSION,
            GapCategory.SCENARIO_DIFFERENCE,
            GapCategory.COMPETITOR_DIFFERENCE,
            GapCategory.UNKNOWN,
        }:
            raise ValueError("该差距类型在证据充分前不能直接行动")
        return self


class DiagnosisStatus(str, Enum):
    COMPLETE = "complete"
    NEEDS_REVIEW = "needs_review"
    MEASUREMENT_FAILED = "measurement_failed"


class DiagnosisResult(ContractModel):
    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    status: DiagnosisStatus
    gaps: tuple[EntityGap, ...] = ()
    actionable_gap_ids: tuple[str, ...] = ()
    review_reasons: tuple[str, ...] = ()
    measurement_error: str = ""

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        gap_ids = {gap.gap_id for gap in self.gaps}
        if not set(self.actionable_gap_ids) <= gap_ids:
            raise ValueError("actionable_gap_ids 必须来自当前差距")
        expected = tuple(gap.gap_id for gap in self.gaps if gap.actionable)
        if self.actionable_gap_ids != expected:
            raise ValueError("actionable_gap_ids 必须与差距的行动标记一致")
        if self.status == DiagnosisStatus.MEASUREMENT_FAILED and self.gaps:
            raise ValueError("测量失败不能产生可改稿差距")
        return self


def _normalized(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _fact_scope(
    task: EntityOptimizationTask,
    relevant_fact_ids: Sequence[str],
) -> tuple[Fact, ...]:
    eligible = {
        fact.fact_id: fact
        for fact in task.facts_for_generation()
    }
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


def _intent_for_query(
    task: EntityOptimizationTask, query_id: str
) -> IntentType:
    for cluster in task.intent_clusters:
        if any(query.query_id == query_id for query in cluster.queries):
            return cluster.intent
    raise ValueError(f"问题 {query_id} 不在任务意图簇中")


def _fact_evidence(fact: Fact) -> GapEvidence:
    return GapEvidence(
        kind=GapEvidenceKind.AUTHORITATIVE_FACT,
        ref_id=fact.fact_id,
        excerpt=fact.value,
    )


def _claim_evidence(claim: ObservedClaim) -> GapEvidence:
    return GapEvidence(
        kind=GapEvidenceKind.ANSWER_SPAN,
        ref_id=claim.claim_id,
        start=claim.start,
        end=claim.end,
        excerpt=claim.quote,
    )


def _chunk_evidence(occurrence, kind: GapEvidenceKind) -> GapEvidence:
    return GapEvidence(
        kind=kind,
        ref_id=occurrence.chunk.chunk_id,
        asset_id=occurrence.chunk.asset_id,
        asset_version_id=occurrence.chunk.asset_version_id,
        start=occurrence.start,
        end=occurrence.end,
        excerpt=occurrence.chunk.text[
            max(0, occurrence.start - 12) : min(
                len(occurrence.chunk.text), occurrence.end + 12
            )
        ],
    )


def _retrieval_evidence(hit: RetrievalHit) -> GapEvidence:
    return GapEvidence(
        kind=GapEvidenceKind.RETRIEVED_SNIPPET,
        ref_id=hit.chunk_id,
        asset_id=hit.asset_id,
        asset_version_id=hit.asset_version_id,
        rank=hit.rank,
        excerpt=hit.offered_text,
    )


def _claim_matches_fact(claim: ObservedClaim, fact: Fact) -> bool:
    if len(claim.subject_candidate_entity_ids) > 1:
        return False
    if claim.subject_entity_id is not None:
        if claim.subject_entity_id != fact.entity_id:
            return False
    elif fact.entity_id not in claim.subject_candidate_entity_ids:
        return False
    if _normalized(claim.attribute) != _normalized(fact.attribute):
        return False
    fact_version = _normalized(fact.applies_to_version)
    claim_version = _normalized(claim.version_text)
    if fact_version and claim_version and fact_version != claim_version:
        return False
    return True


def _claim_overlaps_fact(claim: ObservedClaim, fact: Fact) -> bool:
    assertion = _normalized(claim.assertion)
    value = _normalized(fact.value)
    if not assertion or not value:
        return False
    return value in assertion or (
        len(assertion) >= 4 and assertion in value
    )


def _constraint_missing(claim: ObservedClaim, fact: Fact) -> bool:
    if claim.quantifier != ClaimQuantifier.ALL:
        return False
    fact_version = _normalized(fact.applies_to_version)
    if fact_version and (
        not claim.version_text
        or _normalized(claim.version_text) != fact_version
    ):
        return True
    if fact.conditions:
        claim_context = _normalized(
            " ".join([*claim.conditions, claim.assertion])
        )
        if any(
            _normalized(condition) not in claim_context
            for condition in fact.conditions
        ):
            return True
    return False


def _support_status(
    *,
    fact: Fact,
    corpus: FrozenCorpus,
    retrieval: RetrievalResult,
) -> tuple[str, object | None, RetrievalHit | None]:
    """返回 visible / truncated / not_retrieved / no_corpus_evidence。"""
    positive = [
        item
        for item in find_value_occurrences(corpus, fact.value)
        if not item.negated
    ]
    if not positive:
        return "no_corpus_evidence", None, None
    hits = {hit.chunk_id: hit for hit in retrieval.hits}
    matched_hits = [
        (occurrence, hits[occurrence.chunk.chunk_id])
        for occurrence in positive
        if occurrence.chunk.chunk_id in hits
    ]
    if not matched_hits:
        return "not_retrieved", positive[0], None
    visible = [
        (occurrence, hit)
        for occurrence, hit in matched_hits
        if hit.included and occurrence.end <= hit.visible_chars
    ]
    if visible:
        return "visible", visible[0][0], visible[0][1]
    return "truncated", matched_hits[0][0], matched_hits[0][1]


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


def _build_gap(
    *,
    answer: ObservedAnswer,
    category: GapCategory,
    observation: str,
    hypothesis: str,
    verification_method: str,
    confidence: float,
    requires_review: bool,
    actionable: bool,
    facts: Sequence[Fact] = (),
    claims: Sequence[ObservedClaim] = (),
    retrieval_hits: Sequence[RetrievalHit] = (),
    chunks: Sequence = (),
    extra_evidence: Sequence[GapEvidence] = (),
) -> EntityGap:
    evidence: list[GapEvidence] = [*(_fact_evidence(fact) for fact in facts)]
    evidence.extend(_claim_evidence(claim) for claim in claims)
    evidence.extend(_chunk_evidence(item, GapEvidenceKind.ASSET_CHUNK) for item in chunks)
    evidence.extend(_retrieval_evidence(hit) for hit in retrieval_hits)
    evidence.extend(extra_evidence)
    fact_ids = tuple(dict.fromkeys(fact.fact_id for fact in facts))
    claim_ids = tuple(dict.fromkeys(claim.claim_id for claim in claims))
    chunk_ids = tuple(
        dict.fromkeys(
            [
                *(item.chunk.chunk_id for item in chunks),
                *(hit.chunk_id for hit in retrieval_hits),
            ]
        )
    )
    digest = sha256_text(
        f"{answer.answer_id}|{category.value}|"
        f"{','.join(fact_ids)}|{','.join(claim_ids)}|"
        f"{','.join(chunk_ids)}|{observation}"
    )[:16]
    return EntityGap(
        gap_id="gap-" + digest,
        query_id=answer.query_id,
        answer_id=answer.answer_id,
        category=category,
        fact_ids=fact_ids,
        claim_ids=claim_ids,
        chunk_ids=chunk_ids,
        observation=observation,
        causal_hypothesis=hypothesis,
        verification_method=verification_method,
        confidence=confidence,
        requires_human_review=requires_review,
        actionable=actionable,
        evidence=tuple(evidence),
    )


def diagnose_answer(
    *,
    task: EntityOptimizationTask,
    answer: ObservedAnswer,
    corpus: FrozenCorpus,
    retrieval: RetrievalResult,
    relevant_fact_ids: Sequence[str],
    review_threshold: float = 0.75,
) -> DiagnosisResult:
    """对照权威事实、资产原文、实际检索片段和回答判断信息差距。"""
    if not 0 <= review_threshold <= 1:
        raise ValueError("review_threshold 必须在 [0,1]")
    if corpus.source_snapshot_id != task.snapshot.snapshot_id:
        raise ValueError("语料快照与任务知识快照不一致")
    if corpus.source_snapshot_sha256 != sha256_text(
        task.snapshot.model_dump_json()
    ):
        raise ValueError("语料冻结的知识快照内容与任务当前快照不一致")
    if retrieval.corpus_id != corpus.corpus_id:
        raise ValueError("检索记录不属于该冻结语料")
    if retrieval.query != answer.query_text:
        raise ValueError("检索问题与原答问题不一致")
    if answer.status != SampleStatus.OK:
        return DiagnosisResult(
            answer_id=answer.answer_id,
            query_id=answer.query_id,
            status=DiagnosisStatus.MEASUREMENT_FAILED,
            measurement_error=answer.error,
            review_reasons=("measurement_failed",),
        )
    intent = _intent_for_query(task, answer.query_id)
    facts = _fact_scope(task, relevant_fact_ids)
    gaps: list[EntityGap] = []
    reasons: list[str] = []
    # 名称/别名歧义先单列，避免把错误主体的断言用来解释目标事实。
    for claim in answer.claims:
        if len(claim.subject_candidate_entity_ids) > 1:
            reasons.append(f"ambiguous_subject:{claim.claim_id}")
            gaps.append(
                _build_gap(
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
    for fact in facts:
        source_occurrences = find_value_occurrences(corpus, fact.value)
        negative = [item for item in source_occurrences if item.negated]
        claims = [
            claim for claim in answer.claims if _claim_matches_fact(claim, fact)
        ]
        ambiguous_related = [
            claim
            for claim in answer.claims
            if len(claim.subject_candidate_entity_ids) > 1
            and _normalized(claim.attribute) == _normalized(fact.attribute)
        ]
        if not claims and ambiguous_related:
            # 主体歧义已单独记录，不能把同一断言再当作确定的目标遗漏。
            continue
        if negative:
            chunk_ids = tuple(
                dict.fromkeys(item.chunk.chunk_id for item in negative)
            )
            gaps.append(
                _build_gap(
                    answer=answer,
                    category=GapCategory.SOURCE_CONFLICT,
                    observation=(
                        "公开语料中对同一批准事实原值存在否定表述，"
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
            )
            continue
        if claims:
            supports: list[ObservedClaim] = []
            contradictions: list[ObservedClaim] = []
            uncertain: list[ObservedClaim] = []
            for claim in claims:
                if not _claim_overlaps_fact(claim, fact):
                    uncertain.append(claim)
                elif _constraint_missing(claim, fact):
                    contradictions.append(claim)
                elif claim.polarity == ClaimPolarity.NEGATED:
                    contradictions.append(claim)
                elif (
                    claim.polarity == ClaimPolarity.AFFIRMED
                    and value_has_negated_occurrence(
                        claim.assertion, fact.value
                    )
                ):
                    contradictions.append(claim)
                elif claim.polarity == ClaimPolarity.AFFIRMED:
                    supports.append(claim)
                else:
                    uncertain.append(claim)
            if contradictions and supports:
                reasons.append(f"conflicting_claims:{fact.fact_id}")
                gaps.append(
                    _build_gap(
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
                )
            elif contradictions:
                low_confidence = any(
                    claim.confidence < review_threshold
                    or claim.requires_review
                    for claim in contradictions
                )
                reason = "断言与批准事实相反"
                if any(_constraint_missing(claim, fact) for claim in contradictions):
                    reason = "断言省略或扩大了批准事实的版本/条件范围"
                gaps.append(
                    _build_gap(
                        answer=answer,
                        category=GapCategory.FACT_ERROR,
                        observation=(
                            f"{reason}；原答引文："
                            + "；".join(claim.quote for claim in contradictions)
                        ),
                        hypothesis=(
                            "回答可能误读了检索片段，或缺少限定条件；"
                            "需在独立核验后由后续规划决定修正来源。"
                        ),
                        verification_method=(
                            "核对原答、实际检索片段和来源版本；仅以批准事实纠正错误表述。"
                        ),
                        confidence=min(
                            0.95,
                            min(claim.confidence for claim in contradictions),
                        ),
                        requires_review=low_confidence,
                        actionable=not low_confidence,
                        facts=[fact],
                        claims=contradictions,
                    )
                )
            elif uncertain:
                low_confidence = all(
                    claim.confidence < review_threshold or claim.requires_review
                    for claim in uncertain
                )
                gaps.append(
                    _build_gap(
                        answer=answer,
                        category=GapCategory.UNKNOWN,
                        observation="原答存在相关断言，但无法与批准事实可靠对齐。",
                        hypothesis="可能是同义表达、版本歧义或提取置信度不足。",
                        verification_method="人工核对断言主体、属性和限定条件，必要时重新提取。",
                        confidence=min(
                            [claim.confidence for claim in uncertain] or [0.3]
                        ),
                        requires_review=True,
                        actionable=False,
                        facts=[fact],
                        claims=uncertain,
                    )
                )
            if claims:
                continue
        status, occurrence, hit = _support_status(
            fact=fact,
            corpus=corpus,
            retrieval=retrieval,
        )
        if status == "no_corpus_evidence":
            gaps.append(
                _build_gap(
                    answer=answer,
                    category=GapCategory.UNKNOWN,
                    observation=(
                        "原答没有对应断言，冻结语料中也未逐字定位到批准事实原值；"
                        "这不等于企业不具备该事实。"
                    ),
                    hypothesis=(
                        "证据可能未进入公开语料、由其他措辞表达，或事实与语料版本不匹配。"
                    ),
                    verification_method=(
                        "检查事实证据来源和公开资产版本，并做人工语义核对；"
                        "证据不足前不据此改稿。"
                    ),
                    confidence=0.3,
                    requires_review=True,
                    actionable=False,
                    facts=[fact],
                )
            )
            continue
        if status == "not_retrieved":
            gaps.append(
                _build_gap(
                    answer=answer,
                    category=GapCategory.RETRIEVAL_OMISSION,
                    observation=(
                        "批准事实原值存在于冻结语料分块中，但该分块未进入本次 Top-k 结果。"
                    ),
                    hypothesis=(
                        "可能是问题措辞与内容不匹配，或需要改善证据结构和可检索表达。"
                    ),
                    verification_method=(
                        "复现固定检索排名，核对问题意图和相关分块，再决定是否调整内容位置或表达。"
                    ),
                    confidence=0.9,
                    requires_review=False,
                    actionable=True,
                    facts=[fact],
                    chunks=[occurrence] if occurrence is not None else (),
                )
            )
            continue
        if status == "truncated":
            evidence = []
            if occurrence is not None:
                evidence.append(
                    _chunk_evidence(occurrence, GapEvidenceKind.ASSET_CHUNK)
                )
            gaps.append(
                _build_gap(
                    answer=answer,
                    category=GapCategory.CONTEXT_TRUNCATION,
                    observation=(
                        "相关分块已进入 Top-k，但事实原值位于实际提供的正文预算之外。"
                    ),
                    hypothesis="固定上下文预算截断了支持事实，回答缺少可见证据。",
                    verification_method=(
                        "核对命中排名和可见字符边界，比较完整分块与实际提供片段后复测。"
                    ),
                    confidence=0.92,
                    requires_review=False,
                    actionable=True,
                    facts=[fact],
                    retrieval_hits=[hit] if hit is not None else (),
                    extra_evidence=evidence,
                )
            )
            continue
        # visible 且无相关断言：再区分问答遗漏、场景适配和竞品呈现。
        extra_evidence = []
        if occurrence is not None:
            extra_evidence.append(
                _chunk_evidence(occurrence, GapEvidenceKind.ASSET_CHUNK)
            )
        if intent in {IntentType.DISCOVERY, IntentType.SELECTION}:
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
            gaps.append(
                _build_gap(
                    answer=answer,
                    category=category,
                    observation=observation_text,
                    hypothesis=hypothesis,
                    verification_method=verification,
                    confidence=confidence,
                    requires_review=True,
                    actionable=False,
                    facts=[fact],
                    claims=competitor_claims if competitor_claims else (),
                    retrieval_hits=[hit] if hit is not None else (),
                    extra_evidence=extra_evidence,
                )
            )
            continue
        gaps.append(
            _build_gap(
                answer=answer,
                category=GapCategory.FACT_OMISSION,
                observation="批准事实及证据可见，但原答没有对应断言。",
                hypothesis="回答遗漏了可用于回答问题的已公开事实。",
                verification_method="核对原答是否存在同义断言，再在后续规划中评估是否补充证据或表达。",
                confidence=0.85,
                requires_review=False,
                actionable=True,
                facts=[fact],
                retrieval_hits=[hit] if hit is not None else (),
                extra_evidence=extra_evidence,
            )
        )
    if answer.requires_review:
        reasons.extend(
            f"low_confidence_claim:{claim.claim_id}"
            for claim in answer.claims
            if claim.requires_review
        )
    actionable = tuple(gap.gap_id for gap in gaps if gap.actionable)
    status = (
        DiagnosisStatus.NEEDS_REVIEW
        if any(gap.requires_human_review for gap in gaps)
        or bool(answer.requires_review)
        else DiagnosisStatus.COMPLETE
    )
    return DiagnosisResult(
        answer_id=answer.answer_id,
        query_id=answer.query_id,
        status=status,
        gaps=tuple(gaps),
        actionable_gap_ids=actionable,
        review_reasons=tuple(dict.fromkeys(reasons)),
    )
