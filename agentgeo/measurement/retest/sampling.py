"""按题交错安排复测，记录每次回答尝试及未完成的槽位。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Literal

from agentgeo.core import QueryItem, SampleStatus, sha256_text
from agentgeo.knowledge import EntityOptimizationTask, IntentType
from agentgeo.llm import BudgetExceeded, BudgetLedger, BudgetTracker
from agentgeo.measurement.retrieval import RetrievalResult

from .contracts import GeneratedAnswer, RetestAttemptRecord, RetestUnresolved
from .judge import RetestAnswerProvider


@dataclass(frozen=True)
class SampleSlot:
    intent: IntentType
    query: QueryItem
    repeat: int
    arm: Literal["baseline", "candidate"]

    def request_ids(self, run_id: str, attempt: int) -> tuple[str, str]:
        key = f"{run_id}|{self.arm}|{self.query.query_id}|{self.repeat}|{attempt}"
        return "retest-answer-" + sha256_text(key)[:20], "retest-request-" + sha256_text(key + "|request")[:20]

    def unfinished(self, reason: str) -> RetestUnresolved:
        return RetestUnresolved(
            query_id=self.query.query_id, intent=self.intent, arm=self.arm, repeat=self.repeat, reason=reason,
            detail="候选语料与基线索引无变化" if reason == "candidate_index_unchanged" else "槽位未完成",
        )


def plan_slots(task: EntityOptimizationTask) -> list[SampleSlot]:
    slots = []
    for cluster in task.intent_clusters:
        for query in cluster.queries:
            for repeat in range(1, task.measurement_plan.repeats + 1):
                arms = ("baseline", "candidate") if repeat % 2 else ("candidate", "baseline")
                slots.extend(SampleSlot(cluster.intent, query, repeat, arm) for arm in arms)
    return slots


async def answer_slot(
    *, run_id: str, slot: SampleSlot, retrieval: RetrievalResult, answerer: RetestAnswerProvider,
    max_attempts: int, budget: BudgetTracker | BudgetLedger | None, attempts: list[RetestAttemptRecord],
) -> tuple[GeneratedAnswer, RetestAttemptRecord]:
    """先保存每次实际尝试。重试中预算耗尽时保留已发生的用量，向上层报告停止。"""
    visible = {f"R{hit.rank}" for hit in retrieval.hits if hit.included}
    operation_key = f"{run_id}:{slot.arm}:{slot.query.query_id}:{slot.repeat}"
    for attempt in range(1, max_attempts + 1):
        answer_id, request_id = slot.request_ids(run_id, attempt)
        try:
            operation = (budget.operation(operation_key, attempt=attempt)
                         if isinstance(budget, BudgetLedger) else nullcontext())
            with operation:
                answer = await answerer.answer(
                    answer_id=answer_id, query=slot.query, retrieval=retrieval, budget=budget,
                )
        except BudgetExceeded:
            raise
        except Exception as exc:
            version = getattr(answerer, "model_version", "unknown-answerer")
            answer = GeneratedAnswer(
                status=SampleStatus.ERROR, error=f"{type(exc).__name__}: {exc}",
                model_version=str(version)[:128] or "unknown-answerer", client_attempts=attempt,
            )
        if answer.status == SampleStatus.OK and not set(answer.cited_labels) <= visible:
            answer = GeneratedAnswer(
                status=SampleStatus.INVALID_RESPONSE, error="引用了不存在的可见片段标签",
                model_version=answer.model_version, raw_response=answer.raw_response,
                usage=answer.usage, client_attempts=answer.client_attempts,
            )
        record = RetestAttemptRecord(
            request_id=request_id, answer_id=answer_id, query_id=slot.query.query_id,
            intent=slot.intent, arm=slot.arm, repeat=slot.repeat, attempt=attempt,
            status=answer.status, error=answer.error, usage=answer.usage,
        )
        attempts.append(record)
        if answer.status == SampleStatus.OK or attempt == max_attempts:
            return answer, record
    raise ValueError("每个复测槽位至少需要一次尝试")
