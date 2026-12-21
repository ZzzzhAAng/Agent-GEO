"""T07 实体复测：隔离重建索引、同批配对、按意图比较。"""
from __future__ import annotations

from fractions import Fraction
from typing import Protocol, Sequence

from geo_platform.core import QueryItem, SampleStatus, sha256_text
from geo_platform.knowledge import (
    AssetControl,
    EntityOptimizationTask,
    IntentType,
    KnowledgeSnapshot,
)
from geo_platform.llm import (
    BudgetExceeded,
    BudgetLedger,
    BudgetTracker,
)
from geo_platform.measurement.retest_contracts import (
    GeneratedAnswer,
    RetestApproval,
    RetestAttemptRecord,
    RetestConfig,
    RetestIndexSummary,
    RetestIntentComparison,
    RetestJudgment,
    RetestMetricCell,
    RetestMetricSpec,
    RetestObservation,
    RetestRunResult,
    RetestRunStatus,
    RetestUnresolved,
)
from geo_platform.measurement.retrieval import (
    FrozenCorpus,
    RetrievalResult,
    build_frozen_corpus,
    retrieve,
)

from .entity_execution import EntityExecutionResult, ExecutionBatchStatus


class RetestAdmissionError(ValueError):
    """候选未获批或复测输入不一致。"""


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


def snapshot_sha256(snapshot: KnowledgeSnapshot) -> str:
    return sha256_text(snapshot.model_dump_json())


class RuleBasedRetestJudge:
    """无模型基线：只提供目标提及与自有来源引用两项判定。"""

    judge_version = "rule-mention-citation-v1"

    def __init__(
        self,
        target_aliases: Sequence[str],
        *,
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
        answer_text = answer.answer.casefold()
        mention = 1.0 if any(alias in answer_text for alias in self._aliases) else 0.0
        target_ids = (
            set(self._target_asset_ids)
            if self._target_asset_ids is not None
            else {
                asset.asset_id
                for asset in snapshot.assets
                if asset.control != AssetControl.EXTERNAL_READ_ONLY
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
        return RetestJudgment(
            judge_version=self.judge_version,
            metrics={
                "target_mention": mention,
                "target_citation": citation,
            },
        )


def _mean(values: Sequence[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


class EntityRetestRunner:
    def __init__(
        self,
        *,
        answerer: RetestAnswerProvider,
        judge: RetestJudge,
        config: RetestConfig | None = None,
    ):
        self._answerer = answerer
        self._judge = judge
        self._config = config or RetestConfig()

    @staticmethod
    def _require_admission(
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        approval: RetestApproval,
    ) -> None:
        if (
            execution.task_id != task.task_id
            or execution.status != ExecutionBatchStatus.COMPLETED
            or not execution.verification_ready
            or execution.candidate_snapshot is None
        ):
            raise RetestAdmissionError("只有完整且可核验的执行候选可以进入复测")
        if execution.accepted_snapshot_id != task.snapshot.snapshot_id:
            raise RetestAdmissionError("执行结果不是基于当前已接受快照")
        if not execution.accepted_snapshot_unchanged:
            raise RetestAdmissionError("执行结果改变了已接受快照")
        candidate = execution.candidate_snapshot
        if approval.status != "approved":
            raise RetestAdmissionError("没有已批准的独立核验凭据")
        if (
            approval.task_id != task.task_id
            or approval.plan_id != execution.plan_id
            or approval.execution_id != execution.execution_id
            or approval.accepted_snapshot_id != task.snapshot.snapshot_id
            or approval.candidate_snapshot_id != candidate.snapshot_id
        ):
            raise RetestAdmissionError("核验批准凭据与任务/计划/候选不一致")
        if approval.accepted_snapshot_sha256 != snapshot_sha256(task.snapshot):
            raise RetestAdmissionError("批准凭据的已接受快照哈希不一致")
        if approval.candidate_snapshot_sha256 != snapshot_sha256(candidate):
            raise RetestAdmissionError("批准凭据的候选快照哈希不一致")

    @staticmethod
    def _index(corpus: FrozenCorpus) -> RetestIndexSummary:
        return RetestIndexSummary(
            corpus_id=corpus.corpus_id,
            snapshot_id=corpus.source_snapshot_id,
            source_snapshot_sha256=corpus.source_snapshot_sha256,
            config_version=corpus.config.version,
            document_count=len(corpus.documents),
            chunk_count=sum(len(document.chunks) for document in corpus.documents),
        )

    def _visible_labels(self, retrieval: RetrievalResult) -> set[str]:
        return {f"R{hit.rank}" for hit in retrieval.hits if hit.included}

    @staticmethod
    def _answer_id(
        run_id: str, arm: str, query_id: str, repeat: int, attempt: int
    ) -> tuple[str, str]:
        slot = f"{run_id}|{arm}|{query_id}|{repeat}|{attempt}"
        return (
            "retest-answer-" + sha256_text(slot)[:20],
            "retest-request-" + sha256_text(slot + "|request")[:20],
        )

    def _failure_answer(self, exc: Exception, attempt: int) -> GeneratedAnswer:
        version = getattr(self._answerer, "model_version", "unknown-answerer")
        return GeneratedAnswer(
            status=SampleStatus.ERROR,
            error=f"{type(exc).__name__}: {exc}",
            model_version=str(version)[:128] or "unknown-answerer",
            client_attempts=attempt,
        )

    async def run(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        approval: RetestApproval,
        budget: BudgetTracker | BudgetLedger | None = None,
        run_id: str | None = None,
    ) -> RetestRunResult:
        self._require_admission(
            task=task, execution=execution, approval=approval
        )
        candidate_snapshot = execution.candidate_snapshot
        assert candidate_snapshot is not None
        for cluster in task.intent_clusters:
            if cluster.intent not in self._config.intent_metrics:
                raise ValueError(
                    f"复测配置缺少意图指标：{cluster.intent.value}"
                )
        if run_id is not None and not run_id.strip():
            raise ValueError("run_id 不能为空")
        resolved_run_id = run_id or (
            "retest-"
            + sha256_text(
                "|".join(
                    [
                        task.task_id,
                        execution.execution_id,
                        approval.approval_id,
                        self._config.model_dump_json(),
                    ]
                )
            )[:20]
        )
        baseline_corpus = build_frozen_corpus(
            snapshot=task.snapshot,
            as_of=task.as_of,
            config=self._config.retrieval,
        )
        candidate_corpus = build_frozen_corpus(
            snapshot=candidate_snapshot,
            as_of=task.as_of,
            config=self._config.retrieval,
        )
        baseline_index = self._index(baseline_corpus)
        candidate_index = self._index(candidate_corpus)
        planned_slots = []
        for cluster in task.intent_clusters:
            for query in cluster.queries:
                for repeat in range(1, task.measurement_plan.repeats + 1):
                    arms = (
                        ("baseline", "candidate")
                        if repeat % 2 == 1
                        else ("candidate", "baseline")
                    )
                    for arm in arms:
                        planned_slots.append(
                            (cluster.intent, query, repeat, arm)
                        )
        planned_pairs = sum(
            len(cluster.queries) for cluster in task.intent_clusters
        ) * task.measurement_plan.repeats
        planned_answer_slots = len(planned_slots)
        # corpus_id 绑定来源快照，快照 ID 改变但公开文档/分块未变时仍视为无可观测变化。
        no_change = baseline_corpus.documents == candidate_corpus.documents
        observations: list[RetestObservation] = []
        attempts: list[RetestAttemptRecord] = []
        unresolved: list[RetestUnresolved] = []
        retrieval_cache: dict[tuple[str, str], RetrievalResult] = {}
        consecutive_failures = 0
        stop_reason: str | None = (
            "candidate_index_unchanged" if no_change else None
        )
        processed_slots: set[tuple[str, str, int]] = set()

        if not no_change:
            for intent, query, repeat, arm in planned_slots:
                if stop_reason is not None:
                    break
                cache_key = (arm, query.query_id)
                if cache_key not in retrieval_cache:
                    corpus = (
                        baseline_corpus
                        if arm == "baseline"
                        else candidate_corpus
                    )
                    retrieval_cache[cache_key] = retrieve(corpus, query.text)
                retrieval = retrieval_cache[cache_key]
                snapshot = (
                    task.snapshot if arm == "baseline" else candidate_snapshot
                )
                corpus_id = (
                    baseline_corpus.corpus_id
                    if arm == "baseline"
                    else candidate_corpus.corpus_id
                )
                visible_labels = self._visible_labels(retrieval)
                final_answer: GeneratedAnswer | None = None
                attempts_for_slot = 0
                budget_exhausted = False
                for attempt in range(1, self._config.max_attempts_per_slot + 1):
                    answer_id, request_id = self._answer_id(
                        resolved_run_id, arm, query.query_id, repeat, attempt
                    )
                    try:
                        if isinstance(budget, BudgetLedger):
                            operation_key = (
                                f"{resolved_run_id}:{arm}:"
                                f"{query.query_id}:{repeat}"
                            )
                            with budget.operation(
                                operation_key, attempt=attempt
                            ):
                                generated = await self._answerer.answer(
                                    answer_id=answer_id,
                                    query=query,
                                    retrieval=retrieval,
                                    budget=budget,
                                )
                        else:
                            generated = await self._answerer.answer(
                                answer_id=answer_id,
                                query=query,
                                retrieval=retrieval,
                                budget=budget,
                            )
                    except BudgetExceeded:
                        budget_exhausted = True
                        stop_reason = "budget_exhausted"
                        break
                    except Exception as exc:
                        generated = self._failure_answer(exc, attempt)
                    if generated.status == SampleStatus.OK and not set(
                        generated.cited_labels
                    ) <= visible_labels:
                        generated = GeneratedAnswer(
                            status=SampleStatus.INVALID_RESPONSE,
                            error="引用了不存在的可见片段标签",
                            model_version=generated.model_version,
                            raw_response=generated.raw_response,
                            usage=generated.usage,
                            client_attempts=generated.client_attempts,
                        )
                    attempts_for_slot += 1
                    attempts.append(
                        RetestAttemptRecord(
                            request_id=request_id,
                            answer_id=answer_id,
                            query_id=query.query_id,
                            intent=intent,
                            arm=arm,
                            repeat=repeat,
                            attempt=attempt,
                            status=generated.status,
                            error=generated.error,
                            usage=generated.usage,
                        )
                    )
                    final_answer = generated
                    if generated.status == SampleStatus.OK:
                        break
                if budget_exhausted or final_answer is None:
                    break
                hits = {
                    f"R{hit.rank}": hit
                    for hit in retrieval.hits
                    if hit.included
                }
                cited_asset_ids = tuple(
                    dict.fromkeys(
                        hits[label].asset_id
                        for label in final_answer.cited_labels
                        if label in hits
                    )
                )
                cited_chunk_ids = tuple(
                    dict.fromkeys(
                        hits[label].chunk_id
                        for label in final_answer.cited_labels
                        if label in hits
                    )
                )
                judgment: RetestJudgment | None = None
                unresolved_reason: str | None = None
                if final_answer.status == SampleStatus.OK:
                    try:
                        judgment = await self._judge.judge(
                            task=task,
                            query=query,
                            intent=intent,
                            answer=final_answer,
                            retrieval=retrieval,
                            snapshot=snapshot,
                            arm=arm,
                        )
                        metric_name = self._config.intent_metrics[intent].name
                        if judgment.unresolved_reason:
                            unresolved_reason = judgment.unresolved_reason
                        elif judgment.requires_review:
                            unresolved_reason = "judge_requires_review"
                        elif metric_name not in judgment.metrics:
                            unresolved_reason = "primary_metric_missing"
                    except Exception as exc:
                        unresolved_reason = (
                            f"judge_error:{type(exc).__name__}"
                        )
                else:
                    unresolved_reason = f"answer_{final_answer.status.value}"
                observation = RetestObservation(
                    answer_id=answer_id,
                    request_id=request_id,
                    arm=arm,
                    query_id=query.query_id,
                    intent=intent,
                    repeat=repeat,
                    query_text=query.text,
                    snapshot_id=snapshot.snapshot_id,
                    corpus_id=corpus_id,
                    retrieval_id=retrieval.retrieval_id,
                    retrieval_context_sha256=sha256_text(retrieval.context_text),
                    retrieval=retrieval,
                    generated=final_answer,
                    cited_asset_ids=cited_asset_ids,
                    cited_chunk_ids=cited_chunk_ids,
                    judgment=judgment,
                    unresolved_reason=unresolved_reason,
                    attempt_count=attempts_for_slot,
                )
                observations.append(observation)
                processed_slots.add((arm, query.query_id, repeat))
                if final_answer.status != SampleStatus.OK:
                    consecutive_failures += 1
                    if (
                        consecutive_failures
                        >= self._config.max_consecutive_failures
                    ):
                        stop_reason = "consecutive_generation_failures"
                        break
                else:
                    consecutive_failures = 0
        observed_keys = {
            (item.arm, item.query_id, item.repeat) for item in observations
        }
        for intent, query, repeat, arm in planned_slots:
            key = (arm, query.query_id, repeat)
            if key in observed_keys:
                continue
            unresolved.append(
                RetestUnresolved(
                    query_id=query.query_id,
                    intent=intent,
                    arm=arm,
                    repeat=repeat,
                    reason=stop_reason or "not_run",
                    detail=(
                        "候选语料与基线索引无变化"
                        if no_change
                        else "槽位未完成"
                    ),
                )
            )
        for observation in observations:
            if observation.unresolved_reason is not None:
                unresolved.append(
                    RetestUnresolved(
                        query_id=observation.query_id,
                        intent=observation.intent,
                        arm=observation.arm,
                        repeat=observation.repeat,
                        reason=observation.unresolved_reason,
                        answer_id=observation.answer_id,
                        detail=observation.generated.error,
                    )
                )
        comparisons = self._compare(
            task=task,
            config=self._config,
            observations=observations,
            unresolved=unresolved,
            planned_pairs=planned_pairs,
        )
        status = (
            RetestRunStatus.NO_OBSERVABLE_CHANGE
            if no_change
            else RetestRunStatus.STOPPED
            if stop_reason is not None
            else RetestRunStatus.COMPLETED
        )
        retest_id = "retest-" + sha256_text(
            "|".join(
                [
                    resolved_run_id,
                    task.task_id,
                    execution.execution_id,
                    approval.approval_id,
                ]
            )
        )[:20]
        return RetestRunResult(
            retest_id=retest_id,
            task_id=task.task_id,
            plan_id=execution.plan_id,
            execution_id=execution.execution_id,
            approval_id=approval.approval_id,
            run_status=status,
            stop_reason=stop_reason,
            config_version=self._config.version,
            retrieval_config=self._config.retrieval,
            baseline_index=baseline_index,
            candidate_index=candidate_index,
            planned_pairs=planned_pairs,
            planned_answer_slots=planned_answer_slots,
            completed_answer_slots=len(observations),
            retry_count=sum(item.attempt > 1 for item in attempts),
            attempts=tuple(attempts),
            observations=tuple(observations),
            comparisons=tuple(comparisons),
            unresolved=tuple(unresolved),
            accepted_snapshot_unchanged=True,
            model_versions=tuple(
                sorted(
                    {
                        item.generated.model_version
                        for item in observations
                    }
                )
            ),
            judge_versions=tuple(
                sorted(
                    {
                        item.judgment.judge_version
                        for item in observations
                        if item.judgment is not None
                    }
                )
            ),
        )

    def _compare(
        self,
        *,
        task: EntityOptimizationTask,
        config: RetestConfig,
        observations: Sequence[RetestObservation],
        unresolved: Sequence[RetestUnresolved],
        planned_pairs: int,
    ) -> list[RetestIntentComparison]:
        del planned_pairs
        by_key = {
            (item.arm, item.query_id, item.repeat): item
            for item in observations
        }
        comparisons: list[RetestIntentComparison] = []
        intent_order = list(
            dict.fromkeys(cluster.intent for cluster in task.intent_clusters)
        )
        for intent in intent_order:
            spec = config.intent_metrics[intent]
            queries = [
                query
                for cluster in task.intent_clusters
                if cluster.intent == intent
                for query in cluster.queries
            ]
            cells: list[RetestMetricCell] = []
            for query in queries:
                baseline_values: list[Fraction] = []
                candidate_values: list[Fraction] = []
                for repeat in range(1, task.measurement_plan.repeats + 1):
                    baseline = by_key.get(("baseline", query.query_id, repeat))
                    candidate = by_key.get(("candidate", query.query_id, repeat))
                    if baseline is None or candidate is None:
                        continue
                    if baseline.unresolved_reason or candidate.unresolved_reason:
                        continue
                    if baseline.judgment is None or candidate.judgment is None:
                        continue
                    if spec.name not in baseline.judgment.metrics:
                        continue
                    if spec.name not in candidate.judgment.metrics:
                        continue
                    baseline_values.append(
                        Fraction(str(baseline.judgment.metrics[spec.name]))
                    )
                    candidate_values.append(
                        Fraction(str(candidate.judgment.metrics[spec.name]))
                    )
                if not baseline_values:
                    continue
                baseline_mean = _mean(baseline_values)
                candidate_mean = _mean(candidate_values)
                assert baseline_mean is not None and candidate_mean is not None
                delta = candidate_mean - baseline_mean
                improvement = delta if spec.higher_is_better else -delta
                cells.append(
                    RetestMetricCell(
                        query_id=query.query_id,
                        paired_repeats=len(baseline_values),
                        planned_repeats=task.measurement_plan.repeats,
                        baseline_mean=float(baseline_mean),
                        candidate_mean=float(candidate_mean),
                        delta=float(delta),
                        improvement=float(improvement),
                    )
                )
            planned = len(queries) * task.measurement_plan.repeats
            common = sum(cell.paired_repeats for cell in cells)
            coverage = common / planned if planned else None
            baseline_intent = _mean(
                [Fraction(str(cell.baseline_mean)) for cell in cells]
            )
            candidate_intent = _mean(
                [Fraction(str(cell.candidate_mean)) for cell in cells]
            )
            delta_intent = _mean(
                [Fraction(str(cell.delta)) for cell in cells]
            )
            improvement_intent = _mean(
                [Fraction(str(cell.improvement)) for cell in cells]
            )
            if (
                coverage is None
                or coverage < config.min_pair_coverage
                or not cells
            ):
                decision = "insufficient_evidence"
            elif improvement_intent is not None and improvement_intent > 0:
                decision = "improved"
            elif improvement_intent is not None and improvement_intent < 0:
                decision = "regressed"
            else:
                decision = "unchanged"
            unresolved_count = sum(
                item.intent == intent for item in unresolved
            )
            comparisons.append(
                RetestIntentComparison(
                    intent=intent,
                    metric_name=spec.name,
                    higher_is_better=spec.higher_is_better,
                    planned_pairs=planned,
                    common_valid_pairs=common,
                    pair_coverage=coverage,
                    query_cells_total=len(queries),
                    compared_query_cells=len(cells),
                    baseline_mean=(
                        float(baseline_intent)
                        if baseline_intent is not None
                        else None
                    ),
                    candidate_mean=(
                        float(candidate_intent)
                        if candidate_intent is not None
                        else None
                    ),
                    delta=(
                        float(delta_intent)
                        if delta_intent is not None
                        else None
                    ),
                    improvement=(
                        float(improvement_intent)
                        if improvement_intent is not None
                        else None
                    ),
                    decision=decision,
                    cells=tuple(cells),
                    unresolved_count=unresolved_count,
                )
            )
        return comparisons
