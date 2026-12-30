"""按固定顺序绑定断言、原文分块与命中片段，生成可回放的缺口 ID。"""
from __future__ import annotations

from typing import Sequence

from agentgeo.core import Fact, sha256_text

from ..evidence.observation import ObservedAnswer, ObservedClaim
from ..retrieval import RetrievalHit, SupportOccurrence
from .contracts import EntityGap, GapCategory, GapEvidence, GapEvidenceKind


def _fact_evidence(fact: Fact) -> GapEvidence:
    return GapEvidence(
        kind=GapEvidenceKind.AUTHORITATIVE_FACT,
        ref_id=fact.fact_id,
        excerpt=fact.display_value,
    )


def _claim_evidence(claim: ObservedClaim) -> GapEvidence:
    return GapEvidence(
        kind=GapEvidenceKind.ANSWER_SPAN,
        ref_id=claim.claim_id,
        start=claim.start,
        end=claim.end,
        excerpt=claim.quote,
    )


def chunk_evidence(occurrence: SupportOccurrence, kind: GapEvidenceKind) -> GapEvidence:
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
        chunk_start=hit.chunk_start, visible_chars=hit.visible_chars,
        excerpt=hit.offered_text,
    )


def build_gap(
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
    chunks: Sequence[SupportOccurrence] = (),
    extra_evidence: Sequence[GapEvidence] = (),
) -> EntityGap:
    evidence: list[GapEvidence] = [*(_fact_evidence(fact) for fact in facts)]
    evidence.extend(_claim_evidence(claim) for claim in claims)
    evidence.extend(chunk_evidence(item, GapEvidenceKind.ASSET_CHUNK) for item in chunks)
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
