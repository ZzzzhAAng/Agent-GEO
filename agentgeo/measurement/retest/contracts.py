"""T07 实体复测契约：准入批准、观测、判定与按意图比较。"""
from __future__ import annotations

from enum import Enum
from fractions import Fraction
from math import isclose
from typing import Literal, Self, Sequence

from pydantic import Field, model_validator

from agentgeo.core import ContractModel, SampleStatus, TokenUsage, sha256_text
from agentgeo.knowledge import IntentType, KnowledgeSnapshot

from ..metrics.policy import METRICS
from ..retrieval import RetrievalConfig, RetrievalResult


class RetestRunStatus(str, Enum):
    COMPLETED = "completed"
    STOPPED = "stopped"
    NO_OBSERVABLE_CHANGE = "no_observable_change"


class RetestApproval(ContractModel):
    """由 T08 的独立核验签发的整组批准凭据。"""

    approval_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    accepted_snapshot_id: str = Field(min_length=1)
    accepted_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_snapshot_id: str = Field(min_length=1)
    candidate_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verification_record_id: str = Field(min_length=1)
    status: Literal["approved"]


class RetestMetricSpec(ContractModel):
    name: str = Field(min_length=1)
    higher_is_better: bool


def _default_intent_metrics() -> dict[IntentType, RetestMetricSpec]:
    return {
        IntentType.DISCOVERY: RetestMetricSpec(
            name="target_mention", higher_is_better=True
        ),
        IntentType.FACT: RetestMetricSpec(
            name="fact_error_rate", higher_is_better=False
        ),
        IntentType.SELECTION: RetestMetricSpec(
            name="supported_recommendation", higher_is_better=True
        ),
    }


class RetestConfig(ContractModel):
    version: str = Field(default="entity-retest-v2", min_length=1)
    target_entity_id: str | None = Field(default=None, min_length=1)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    intent_metrics: dict[IntentType, RetestMetricSpec] = Field(
        default_factory=_default_intent_metrics
    )
    max_attempts_per_slot: int = Field(default=2, ge=1, le=5)
    max_consecutive_failures: int = Field(default=3, ge=1, le=100)
    min_pair_coverage: float = Field(default=0.95, ge=0, le=1)
    # 独立复测可不绑定企业计划。省略未设置的字段，保留历史配置指纹。
    expected_model_version: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    expected_judge_version: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)


class GeneratedAnswer(ContractModel):
    answer: str = ""
    cited_labels: tuple[str, ...] = ()
    status: SampleStatus
    error: str = ""
    model_version: str = Field(min_length=1)
    raw_response: str = ""
    usage: TokenUsage | None = None
    client_attempts: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _validate_answer(self) -> Self:
        if len(set(self.cited_labels)) != len(self.cited_labels):
            raise ValueError("引用标签不能重复")
        if self.status == SampleStatus.OK:
            if not self.answer.strip():
                raise ValueError("有效回答不能为空")
            if self.error:
                raise ValueError("有效回答不能包含错误")
        else:
            if not self.error.strip():
                raise ValueError("无效或错误回答必须包含错误原因")
            if self.cited_labels:
                raise ValueError("无效或错误回答不能保留引用")
        return self


class RetestAttemptRecord(ContractModel):
    request_id: str = Field(min_length=1)
    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    intent: IntentType
    arm: Literal["baseline", "candidate"]
    repeat: int = Field(ge=1)
    attempt: int = Field(ge=1)
    status: SampleStatus
    error: str = ""
    usage: TokenUsage | None = None


class MetricCounts(ContractModel):
    """单次回答或同题汇总的原始计数，零分母表示无法判定。"""

    numerator: int = Field(ge=0, strict=True)
    denominator: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def _validate_counts(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("指标分子不得超过分母")
        return self


class RetestJudgment(ContractModel):
    judge_version: str = Field(min_length=1)
    metrics: dict[str, float] = Field(default_factory=dict)
    metric_counts: dict[str, MetricCounts] = Field(default_factory=dict)
    requires_review: bool = False
    unresolved_reason: str | None = None

    @model_validator(mode="after")
    def _validate_metrics(self) -> Self:
        for name, value in self.metrics.items():
            if not name.strip():
                raise ValueError("判定指标名不能为空")
            if not 0 <= value <= 1:
                raise ValueError("判定指标值必须在 [0,1]")
        for name, counts in self.metric_counts.items():
            definition = METRICS.get(name)
            if not definition or not definition.requires_counts:
                raise ValueError("该指标不接受断言计数")
            if name in self.metrics and (
                not counts.denominator
                or not isclose(self.metrics[name], counts.numerator / counts.denominator)
            ):
                raise ValueError("指标比例与原始计数不一致")
        return self

    def missing_reason(self, name: str) -> str | None:
        definition = METRICS.get(name)
        if definition and definition.requires_counts:
            if name not in self.metric_counts:
                return "metric_counts_missing"
            if not self.metric_counts[name].denominator:
                return "zero_denominator"
        elif name not in self.metrics:
            return "primary_metric_missing"
        return None


def aggregate_repeats(
    name: str, values: Sequence[RetestJudgment],
) -> tuple[Fraction, MetricCounts | None]:
    """仅接受共同有效的重复。在题内合并断言计数，题间权重由上层决定。"""
    if not values or any(v.missing_reason(name) for v in values):
        raise ValueError("不能汇总缺测或零分母的重复")
    if name in values[0].metric_counts:
        counts = MetricCounts(
            numerator=sum(v.metric_counts[name].numerator for v in values),
            denominator=sum(v.metric_counts[name].denominator for v in values),
        )
        return Fraction(counts.numerator, counts.denominator), counts
    return sum(Fraction(str(v.metrics[name])) for v in values) / len(values), None


class RetestObservation(ContractModel):
    answer_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    arm: Literal["baseline", "candidate"]
    query_id: str = Field(min_length=1)
    intent: IntentType
    repeat: int = Field(ge=1)
    query_text: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    corpus_id: str = Field(min_length=1)
    retrieval_id: str = Field(min_length=1)
    retrieval_context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    retrieval: RetrievalResult
    generated: GeneratedAnswer
    cited_asset_ids: tuple[str, ...] = ()
    cited_chunk_ids: tuple[str, ...] = ()
    judgment: RetestJudgment | None = None
    unresolved_reason: str | None = None
    attempt_count: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_observation(self) -> Self:
        if self.generated.status != SampleStatus.OK and self.judgment is not None:
            raise ValueError("无效回答不得有判定")
        if self.retrieval.retrieval_id != self.retrieval_id:
            raise ValueError("观测的检索 ID 与检索结果不一致")
        if self.retrieval.corpus_id != self.corpus_id:
            raise ValueError("观测的语料 ID 与检索结果不一致")
        if sha256_text(self.retrieval.context_text) != self.retrieval_context_sha256:
            raise ValueError("观测的可见检索上下文哈希不一致")
        for values in (self.cited_asset_ids, self.cited_chunk_ids):
            if len(set(values)) != len(values):
                raise ValueError("引用资产/分块 ID 不能重复")
        return self


class RetestUnresolved(ContractModel):
    query_id: str = Field(min_length=1)
    intent: IntentType
    arm: Literal["baseline", "candidate"]
    repeat: int = Field(ge=1)
    reason: str = Field(min_length=1)
    answer_id: str | None = None
    detail: str = ""


class RetestMetricCell(ContractModel):
    query_id: str = Field(min_length=1)
    paired_repeats: int = Field(ge=1)
    planned_repeats: int = Field(ge=1)
    baseline_counts: MetricCounts | None = None
    candidate_counts: MetricCounts | None = None
    baseline_mean: float = Field(ge=0, le=1)
    candidate_mean: float = Field(ge=0, le=1)
    delta: float = Field(ge=-1, le=1)
    improvement: float = Field(ge=-1, le=1)


class RetestIntentComparison(ContractModel):
    intent: IntentType
    metric_name: str = Field(min_length=1)
    higher_is_better: bool
    planned_pairs: int = Field(ge=0)
    common_valid_pairs: int = Field(ge=0)
    pair_coverage: float | None = Field(default=None, ge=0, le=1)
    query_cells_total: int = Field(ge=0)
    compared_query_cells: int = Field(ge=0)
    baseline_mean: float | None = Field(default=None, ge=0, le=1)
    candidate_mean: float | None = Field(default=None, ge=0, le=1)
    delta: float | None = Field(default=None, ge=-1, le=1)
    improvement: float | None = Field(default=None, ge=-1, le=1)
    decision: Literal[
        "improved", "regressed", "unchanged", "insufficient_evidence"
    ]
    cells: tuple[RetestMetricCell, ...] = ()
    unresolved_count: int = Field(ge=0)


class RetestIndexSummary(ContractModel):
    corpus_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    source_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    config_version: str = Field(min_length=1)
    document_count: int = Field(ge=0)
    chunk_count: int = Field(ge=0)


class RetestRunResult(ContractModel):
    retest_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    approval_id: str = Field(min_length=1)
    run_status: RetestRunStatus
    stop_reason: str | None = None
    config_version: str = Field(min_length=1)
    retrieval_config: RetrievalConfig
    baseline_index: RetestIndexSummary
    candidate_index: RetestIndexSummary
    planned_pairs: int = Field(ge=0)
    planned_answer_slots: int = Field(ge=0)
    completed_answer_slots: int = Field(ge=0)
    retry_count: int = Field(ge=0)
    attempts: tuple[RetestAttemptRecord, ...] = ()
    observations: tuple[RetestObservation, ...] = ()
    comparisons: tuple[RetestIntentComparison, ...] = ()
    unresolved: tuple[RetestUnresolved, ...] = ()
    accepted_snapshot_unchanged: bool
    model_versions: tuple[str, ...] = ()
    judge_versions: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if not self.accepted_snapshot_unchanged:
            raise ValueError("复测不得改变已接受快照")
        if self.completed_answer_slots != len(self.observations):
            raise ValueError("completed_answer_slots 必须等于观测数")
        observation_keys = [
            (item.arm, item.query_id, item.repeat)
            for item in self.observations
        ]
        if len(set(observation_keys)) != len(observation_keys):
            raise ValueError("同一复测槽位不能有重复最终观测")
        if self.run_status == RetestRunStatus.STOPPED and not self.stop_reason:
            raise ValueError("stopped 必须记录停止原因")
        if self.planned_answer_slots != self.planned_pairs * 2:
            raise ValueError("每个配对必须对应基线与候选两个回答槽位")
        if self.retry_count != sum(
            item.attempt > 1 for item in self.attempts
        ):
            raise ValueError("retry_count 必须等于成功发起的重试次数")
        return self


class RetestAdmissionError(ValueError):
    """候选未获批或复测输入不一致。"""


def snapshot_sha256(snapshot: KnowledgeSnapshot) -> str:
    return sha256_text(snapshot.model_dump_json())
