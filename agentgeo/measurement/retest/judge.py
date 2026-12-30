"""复测回答和判分协议，以及基于实体目录的本地规则。"""
from __future__ import annotations

from typing import Protocol, Sequence

from agentgeo.core import QueryItem, SampleStatus, sha256_text
from agentgeo.knowledge import AssetControl, EntityOptimizationTask, IntentType, KnowledgeSnapshot
from agentgeo.knowledge.resolution import target_mention
from agentgeo.llm import BudgetLedger, BudgetTracker
from agentgeo.measurement.metrics.eligibility import judgment_issue
from agentgeo.measurement.retest.contracts import (
    GeneratedAnswer, RetestAttemptRecord, RetestConfig, RetestJudgment, RetestObservation,
)
from agentgeo.measurement.retrieval import RetrievalResult


class RetestAnswerProvider(Protocol):
    async def answer(
        self,
        *,
        answer_id: str,
        query: QueryItem,
        retrieval: RetrievalResult,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> GeneratedAnswer: ...


class RetestJudge(Protocol):
    async def judge(
        self,
        *,
        task: EntityOptimizationTask,
        query: QueryItem,
        intent: IntentType,
        answer: GeneratedAnswer,
        retrieval: RetrievalResult,
        snapshot: KnowledgeSnapshot,
        arm: str,
    ) -> RetestJudgment: ...


class RuleBasedRetestJudge:
    """无模型基线：只提供目标提及与自有来源引用两项判定。"""

    judge_version = "rule-mention-citation-v2"
    supported_metrics = frozenset({"target_mention", "target_citation"})

    def __init__(
        self,
        target_aliases: Sequence[str],
        *,
        target_entity_id: str | None = None,
        target_asset_ids: frozenset[str] | None = None,
    ):
        self._aliases = tuple(
            alias.strip().casefold()
            for alias in target_aliases
            if alias.strip()
        )
        if not self._aliases:
            raise ValueError("目标别名不能为空")
        self._target_asset_ids = target_asset_ids
        self._target_entity_id = target_entity_id

    async def judge(
        self,
        *,
        task: EntityOptimizationTask,
        query: QueryItem,
        intent: IntentType,
        answer: GeneratedAnswer,
        retrieval: RetrievalResult,
        snapshot: KnowledgeSnapshot,
        arm: str,
    ) -> RetestJudgment:
        del task, query, intent, arm
        target = self._target_entity_id
        if target is None:
            # 兼容只传名称的独立复测调用，不能用有歧义的名称猜测唯一主体。
            matches = [e.entity_id for e in snapshot.catalog.entities
                       if all(e.matches(name) for name in self._aliases)]
            if len(matches) != 1:
                return RetestJudgment(judge_version=self.judge_version, unresolved_reason="ambiguous_target")
            target = matches[0]
        snapshot.entity(target)
        mention = target_mention(answer.answer, snapshot.catalog, target)
        target_ids = (
            set(self._target_asset_ids)
            if self._target_asset_ids is not None
            else {
                asset.asset_id
                for asset in snapshot.assets
                if target in asset.subject_entity_ids and asset.control != AssetControl.EXTERNAL_READ_ONLY
            }
        )
        hits = {
            f"R{hit.rank}": hit
            for hit in retrieval.hits
            if hit.included
        }
        cited_assets = {
            hits[label].asset_id
            for label in answer.cited_labels
            if label in hits
        }
        citation = 1.0 if cited_assets & target_ids else 0.0
        if mention is None:
            return RetestJudgment(
                judge_version=self.judge_version, requires_review=True,
                unresolved_reason="ambiguous_target_mention", metrics={"target_citation": citation},
            )
        return RetestJudgment(judge_version=self.judge_version, metrics={
            "target_mention": float(mention), "target_citation": citation,
        })


async def judge_observation(
    *, judge: RetestJudge, config: RetestConfig, task: EntityOptimizationTask,
    judge_snapshot: KnowledgeSnapshot, source_snapshot: KnowledgeSnapshot,
    query: QueryItem, answer: GeneratedAnswer, attempt: RetestAttemptRecord, retrieval: RetrievalResult,
) -> RetestObservation:
    """只向判分器提供已授权视图，用原始冻结目录独立复核目标提及。"""
    hits = {f"R{hit.rank}": hit for hit in retrieval.hits if hit.included}
    cited = [hits[label] for label in answer.cited_labels]
    judgment = None
    if answer.status != SampleStatus.OK:
        reason = f"answer_{answer.status.value}"
    else:
        try:
            judgment = await judge.judge(
                task=task, query=query, intent=attempt.intent, answer=answer,
                retrieval=retrieval, snapshot=judge_snapshot, arm=attempt.arm,
            )
            reason = judgment_issue(judgment, config.intent_metrics[attempt.intent].name)
            target = config.target_entity_id
            if not reason and target and "target_mention" in judgment.metrics:
                mention = target_mention(answer.answer, source_snapshot.catalog, target)
                if mention is None:
                    reason = "ambiguous_target_mention"
                elif float(mention) != judgment.metrics["target_mention"]:
                    reason = "target_mention_mismatch"
        except Exception as exc:
            reason = f"judge_error:{type(exc).__name__}"
    return RetestObservation(
        answer_id=attempt.answer_id, request_id=attempt.request_id, arm=attempt.arm,
        query_id=query.query_id, intent=attempt.intent, repeat=attempt.repeat, query_text=query.text,
        snapshot_id=source_snapshot.snapshot_id, corpus_id=retrieval.corpus_id,
        retrieval_id=retrieval.retrieval_id, retrieval_context_sha256=sha256_text(retrieval.context_text),
        retrieval=retrieval, generated=answer,
        cited_asset_ids=tuple(dict.fromkeys(hit.asset_id for hit in cited)),
        cited_chunk_ids=tuple(dict.fromkeys(hit.chunk_id for hit in cited)),
        judgment=judgment, unresolved_reason=reason, attempt_count=attempt.attempt,
    )
