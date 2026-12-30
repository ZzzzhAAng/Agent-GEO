"""仅在沙箱有检索记录时，区分未命中、截断和证据可见但未作答。"""
from __future__ import annotations

from collections.abc import Sequence

from agentgeo.core import Fact
from agentgeo.knowledge import EntityOptimizationTask, IntentType

from ..evidence.observation import ObservedAnswer
from ..retrieval import RetrievalHit, RetrievalResult, SupportOccurrence
from .contracts import EntityGap, GapCategory, GapEvidenceKind
from .evidence import build_gap, chunk_evidence
from .product_gaps import scenario_gap


def _support_status(
    occurrences: Sequence[SupportOccurrence], retrieval: RetrievalResult,
) -> tuple[str, SupportOccurrence | None, RetrievalHit | None]:
    positive = [item for item in occurrences if not item.conflicting]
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


def retrieval_gap(
    *, task: EntityOptimizationTask, answer: ObservedAnswer, intent: IntentType, fact: Fact,
    occurrences: Sequence[SupportOccurrence], retrieval: RetrievalResult,
) -> EntityGap:
    status, occurrence, hit = _support_status(occurrences, retrieval)
    if status == "no_corpus_evidence":
        return build_gap(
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
    assert occurrence is not None
    if status == "not_retrieved":
        return build_gap(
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
            chunks=[occurrence],
        )
    assert hit is not None
    evidence = [chunk_evidence(occurrence, GapEvidenceKind.ASSET_CHUNK)]
    if status == "truncated":
        return build_gap(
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
            retrieval_hits=[hit],
            extra_evidence=evidence,
        )
    if intent in {IntentType.DISCOVERY, IntentType.SELECTION}:
        return scenario_gap(task, answer, fact, hit, evidence)
    return build_gap(
        answer=answer,
        category=GapCategory.FACT_OMISSION,
        observation="批准事实及证据可见，但原答没有对应断言。",
        hypothesis="回答遗漏了可用于回答问题的已公开事实。",
        verification_method="核对原答是否存在同义断言，再在后续规划中评估是否补充证据或表达。",
        confidence=0.85,
        requires_review=False,
        actionable=True,
        facts=[fact],
        retrieval_hits=[hit],
        extra_evidence=evidence,
    )
