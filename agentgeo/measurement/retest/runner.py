"""控制两组独立复测的执行顺序、停止条件和结果汇总。"""
from __future__ import annotations

from agentgeo.core import SampleStatus, sha256_text
from agentgeo.knowledge import EntityOptimizationTask, KnowledgeSnapshot
from agentgeo.llm import BudgetExceeded, BudgetLedger, BudgetTracker
from agentgeo.measurement.metrics.comparison import compare_intents
from agentgeo.measurement.metrics.eligibility import PairIndex
from agentgeo.measurement.retrieval import retrieve

from .contracts import (
    RetestApproval, RetestAttemptRecord, RetestConfig, RetestObservation,
    RetestRunResult, RetestRunStatus, RetestUnresolved,
)
from .corpus import PreparedCorpora, index_summary, prepare_corpora
from .judge import RetestAnswerProvider, RetestJudge, judge_observation
from .sampling import SampleSlot, answer_slot, plan_slots


def _audit(
    observations: list[RetestObservation], config: RetestConfig,
    slots: list[SampleSlot], stop_reason: str | None,
) -> list[RetestUnresolved]:
    # 串行执行只会留下未完成的尾部。错答和判分失败均有最终观测，单独记录原因。
    unresolved = [slot.unfinished(stop_reason or "not_run") for slot in slots[len(observations):]]
    index = PairIndex(
        observations, model_version=config.expected_model_version, judge_version=config.expected_judge_version,
    )
    for pos, item in enumerate(observations):
        reason = index.reason(item, config.intent_metrics[item.intent].name)
        if reason:
            if not item.unresolved_reason:
                observations[pos] = item.model_copy(update={"unresolved_reason": reason})
            unresolved.append(RetestUnresolved(
                query_id=item.query_id, intent=item.intent, arm=item.arm, repeat=item.repeat,
                reason=reason, answer_id=item.answer_id, detail=item.generated.error,
            ))
    return unresolved


class PairedRetestRunner:
    def __init__(
        self, *, answerer: RetestAnswerProvider, judge: RetestJudge, config: RetestConfig | None = None,
    ):
        self._answerer = answerer
        self._judge = judge
        self._config = config or RetestConfig()

    async def _sample(
        self, *, slots: list[SampleSlot], corpora: PreparedCorpora, task: EntityOptimizationTask,
        candidate: KnowledgeSnapshot, budget: BudgetTracker | BudgetLedger | None, run_id: str,
    ) -> tuple[list[RetestObservation], list[RetestAttemptRecord], str | None]:
        observations: list[RetestObservation] = []
        attempts: list[RetestAttemptRecord] = []
        if corpora.unchanged:
            return observations, attempts, "candidate_index_unchanged"
        cache = {}
        failures = 0
        stop = None
        for slot in slots:
            baseline = slot.arm == "baseline"
            key = (slot.arm, slot.query.query_id)
            if key not in cache:
                corpus = corpora.baseline if baseline else corpora.candidate
                cache[key] = retrieve(corpus, slot.query.text)
            try:
                answer, attempt = await answer_slot(
                    run_id=run_id, slot=slot, retrieval=cache[key], answerer=self._answerer,
                    max_attempts=self._config.max_attempts_per_slot, budget=budget, attempts=attempts,
                )
            except BudgetExceeded:
                stop = "budget_exhausted"
                break
            observations.append(await judge_observation(
                judge=self._judge, config=self._config, task=corpora.judge_task,
                judge_snapshot=corpora.judge_task.snapshot if baseline else corpora.judge_candidate,
                source_snapshot=task.snapshot if baseline else candidate,
                query=slot.query, answer=answer, attempt=attempt, retrieval=cache[key],
            ))
            failures = 0 if answer.status == SampleStatus.OK else failures + 1
            if failures >= self._config.max_consecutive_failures:
                stop = "consecutive_generation_failures"
                break
        return observations, attempts, stop

    async def _measure(
        self, *, task: EntityOptimizationTask, candidate_snapshot: KnowledgeSnapshot,
        changed_fact_ids: frozenset[str], approval: RetestApproval,
        budget: BudgetTracker | BudgetLedger | None = None, run_id: str | None = None,
    ) -> RetestRunResult:
        config = self._config
        for cluster in task.intent_clusters:
            if cluster.intent not in config.intent_metrics:
                raise ValueError(f"复测配置缺少意图指标：{cluster.intent.value}")
        if run_id is not None and not run_id.strip():
            raise ValueError("run_id 不能为空")
        identity = "|".join((task.task_id, approval.execution_id, approval.approval_id))
        run_id = run_id or "retest-" + sha256_text(f"{identity}|{config.model_dump_json()}")[:20]
        corpora = prepare_corpora(
            task=task, candidate_snapshot=candidate_snapshot, changed_fact_ids=changed_fact_ids,
            config=config.retrieval, answerer=self._answerer, judge=self._judge,
        )
        slots = plan_slots(task)
        observations, attempts, stop = await self._sample(
            slots=slots, corpora=corpora, task=task, candidate=candidate_snapshot, budget=budget, run_id=run_id,
        )
        unresolved = _audit(observations, config, slots, stop)
        comparisons = compare_intents(task=task, config=config, observations=observations, unresolved=unresolved)
        status = RetestRunStatus.COMPLETED
        if stop == "candidate_index_unchanged":
            status = RetestRunStatus.NO_OBSERVABLE_CHANGE
        elif stop:
            status = RetestRunStatus.STOPPED
        return RetestRunResult(
            retest_id="retest-" + sha256_text(f"{run_id}|{identity}")[:20],
            task_id=task.task_id, plan_id=approval.plan_id, execution_id=approval.execution_id,
            approval_id=approval.approval_id, run_status=status, stop_reason=stop,
            config_version=config.version, retrieval_config=config.retrieval,
            baseline_index=index_summary(corpora.baseline), candidate_index=index_summary(corpora.candidate),
            planned_pairs=len(slots) // 2, planned_answer_slots=len(slots),
            completed_answer_slots=len(observations), retry_count=sum(item.attempt > 1 for item in attempts),
            attempts=tuple(attempts), observations=tuple(observations), comparisons=tuple(comparisons),
            unresolved=tuple(unresolved), accepted_snapshot_unchanged=True,
            model_versions=tuple(sorted({item.generated.model_version for item in observations})),
            judge_versions=tuple(sorted({item.judgment.judge_version for item in observations if item.judgment})),
        )
