"""核对冻结输入，按产品和事实汇总缺口、可行动项与待复核原因。"""
from __future__ import annotations

from typing import Literal, Sequence

from agentgeo.core import SampleStatus, sha256_text
from agentgeo.knowledge import EntityOptimizationTask, IntentType

from ..evidence.observation import ObservedAnswer
from ..retrieval import FrozenCorpus, RetrievalResult
from .contracts import DiagnosisResult, DiagnosisStatus, EntityGap, GapCategory, GapEvidence, GapEvidenceKind
from .fact_gaps import fact_gaps
from .product_gaps import product_gaps

__all__ = [
    "DiagnosisResult", "DiagnosisStatus", "EntityGap", "GapCategory", "GapEvidence", "GapEvidenceKind",
    "diagnose_answer",
]


def _intent_for_query(task: EntityOptimizationTask, answer: ObservedAnswer) -> IntentType:
    for cluster in task.intent_clusters:
        if any(q.query_id == answer.query_id and q.text == answer.query_text for q in cluster.queries):
            return cluster.intent
    raise ValueError("原答题号和正文必须匹配冻结问集")


def diagnose_answer(
    *,
    task: EntityOptimizationTask,
    answer: ObservedAnswer,
    corpus: FrozenCorpus,
    retrieval: RetrievalResult | None,
    relevant_fact_ids: Sequence[str],
    target_entity_id: str | None = None,
    measurement_mode: Literal["sandbox", "natural"] = "sandbox",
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
    natural = measurement_mode == "natural"
    if measurement_mode not in {"natural", "sandbox"} or natural != (retrieval is None):
        raise ValueError("自然观察不接收模拟检索结果，沙箱必须提供检索记录")
    if retrieval and retrieval.corpus_id != corpus.corpus_id:
        raise ValueError("检索记录不属于该冻结语料")
    intent = _intent_for_query(task, answer)
    if retrieval and retrieval.query != answer.query_text:
        raise ValueError("检索问题与原答问题不一致")
    if answer.status != SampleStatus.OK:
        return DiagnosisResult(
            measurement_mode=measurement_mode,
            answer_id=answer.answer_id,
            query_id=answer.query_id,
            status=DiagnosisStatus.MEASUREMENT_FAILED,
            measurement_error=answer.error,
            review_reasons=("measurement_failed",),
        )
    gaps = product_gaps(task, answer, target_entity_id, intent)
    findings, reasons = fact_gaps(
        task=task, answer=answer, corpus=corpus, retrieval=retrieval, relevant_fact_ids=relevant_fact_ids,
        target_entity_id=target_entity_id, intent=intent, review_threshold=review_threshold,
    )
    gaps.extend(findings)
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
        or bool(answer.requires_review) or "claims_not_evaluated" in reasons
        else DiagnosisStatus.COMPLETE
    )
    return DiagnosisResult(
        measurement_mode=measurement_mode,
        answer_id=answer.answer_id,
        query_id=answer.query_id,
        status=status,
        gaps=tuple(gaps),
        actionable_gap_ids=actionable,
        review_reasons=tuple(dict.fromkeys(reasons)),
    )
