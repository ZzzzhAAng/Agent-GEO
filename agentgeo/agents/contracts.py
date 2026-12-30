"""主 Agent 和五个子 Agent 的结构化契约。"""
from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentgeo import _compat_exports
from agentgeo.core import VerificationDecision as VerificationDecision
from agentgeo.core.protocols import FACT_MODEL_TOOLS, PageEditTool


class _AgentModel(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False,
        extra="forbid", frozen=True, str_strip_whitespace=True
    )


class DiagnosisDecision(_AgentModel):
    action: Literal["edit", "no_change", "needs_evidence"]
    root_cause: str = Field(min_length=1)
    explanation: str = Field(min_length=1)
    key_deficiency: str = Field(min_length=1)
    evidence: str = ""
    required_fact_ids: tuple[str, ...] = ()
    severity: Literal["low", "medium", "high", "critical"] = "medium"

    def eligible_tools(self, allowed: frozenset[str]) -> frozenset[str]:
        """单页规划和直接编辑共用同一诊断约束。没有依据时不能用排版代替补证。"""
        if self.action != "edit":
            return frozenset()
        if self.root_cause == "STRUCTURAL_WEAKNESS":
            return frozenset() if self.required_fact_ids else allowed.intersection({"structure_optimization"})
        if not self.required_fact_ids:
            return frozenset()
        if self.root_cause == "BURIED_ANSWER":
            return allowed.intersection({"bluf_optimization"})
        if self.root_cause in {"MISSING_INFO", "SEMANTIC_IRRELEVANCE"}:
            return allowed.intersection({"entity_injection"})
        return allowed.intersection(FACT_MODEL_TOOLS)

    @model_validator(mode="after")
    def _validate_decision(self) -> Self:
        if len(set(self.required_fact_ids)) != len(self.required_fact_ids):
            raise ValueError("required_fact_ids 不能重复")
        if self.action != "edit" and self.required_fact_ids:
            raise ValueError("只有 edit 决策可以指定 required_fact_ids")
        return self


def _validate_tool_facts(tool: PageEditTool, fact_ids: tuple[str, ...]) -> None:
    if len(set(fact_ids)) != len(fact_ids):
        raise ValueError("fact_ids 不能重复")
    if tool in FACT_MODEL_TOOLS:
        if not fact_ids or any(not key for key in fact_ids):
            raise ValueError("该工具必须指定有效的批准事实 ID")
    elif fact_ids:
        raise ValueError("结构工具不接收事实参数，fact_ids 必须为空")


class ActionPlan(_AgentModel):
    """单页编辑的执行计划，可由策略规划、人工或规则给出。

    它只记录"选哪个工具、用哪些批准事实、解决哪个缺口"；内容生成 Agent
    仍然只接收批准事实 ID，不能自行编造事实。
    """

    plan_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    target_gap: str = Field(min_length=1)
    selected_tool: PageEditTool
    fact_ids: tuple[str, ...] = ()
    priority: Literal["high", "medium", "low"] = "medium"
    expected_metrics: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_plan(self) -> Self:
        _validate_tool_facts(self.selected_tool, self.fact_ids)
        return self


class DiagnosisHypothesis(_AgentModel):
    """与 query_id 绑定的诊断结论，供策略规划 Agent 引用。"""

    hypothesis_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    query_text: str = ""
    diagnosis: DiagnosisDecision


class StrategyConstraints(_AgentModel):
    """策略规划时人工给定的预算/风险边界。"""

    max_actions: int = Field(default=5, ge=1, le=50)
    max_cost_cny: float | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, ge=1)
    risk_tolerance: Literal["low", "medium", "high"] = "medium"


class ExpectedMetric(_AgentModel):
    """可追溯到具体题目的预期指标变化。"""

    query_id: str = Field(min_length=1)
    metric: Literal[
        "target_mentioned",
        "supported_recommendation",
        "factual_accuracy",
        "required_fact_coverage",
    ]
    direction: Literal["increase", "unchanged", "decrease"]
    expected_delta: float = Field(
        default=0.0,
        ge=-1.0,
        le=1.0,
        description="按 0–1 比例差表述；+0.25 表示预期从 0.5 升到 0.75",
    )
    rationale: str = Field(min_length=1)


class RiskAssessment(_AgentModel):
    level: Literal["low", "medium", "high"] = "medium"
    factors: tuple[str, ...] = ()
    mitigations: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_risk(self) -> Self:
        if any(not factor.strip() for factor in self.factors):
            raise ValueError("风险因素不能为空")
        if any(not mitigation.strip() for mitigation in self.mitigations):
            raise ValueError("缓解措施不能为空")
        if self.level == "high" and not self.mitigations:
            raise ValueError("高风险策略必须至少给出一条缓解措施")
        return self


class RankedAction(_AgentModel):
    rank: int = Field(ge=1)
    action_plan: ActionPlan
    rationale: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    expected_metrics: tuple[ExpectedMetric, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_expected_metrics(self) -> Self:
        if any(
            metric.query_id != self.action_plan.query_id
            for metric in self.expected_metrics
        ):
            raise ValueError("预期指标必须绑定到该行动对应的 query_id")
        return self


class StrategyPlan(_AgentModel):
    """策略规划 Agent 的输出：排序后的行动计划 + 暂缓项 + 风险。"""

    plan_id: str = Field(min_length=1)
    ranked_actions: tuple[RankedAction, ...] = ()
    deferred_query_ids: tuple[str, ...] = ()
    risk_assessment: RiskAssessment
    rationale: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_plan(self) -> Self:
        ranks = tuple(action.rank for action in self.ranked_actions)
        if ranks != tuple(range(1, len(ranks) + 1)):
            raise ValueError("ranked_actions 的 rank 必须从 1 开始连续递增")
        query_ids = tuple(
            action.action_plan.query_id for action in self.ranked_actions
        )
        if len(set(query_ids)) != len(query_ids):
            raise ValueError("同一 query_id 只能出现一个行动")
        plan_ids = tuple(
            action.action_plan.plan_id for action in self.ranked_actions
        )
        if len(set(plan_ids)) != len(plan_ids):
            raise ValueError("action_plan.plan_id 不能重复")
        if len(set(self.deferred_query_ids)) != len(self.deferred_query_ids):
            raise ValueError("deferred_query_ids 不能重复")
        overlap = set(query_ids) & set(self.deferred_query_ids)
        if overlap:
            raise ValueError(
                "同一 query_id 不能既在行动列表中又在 deferred_query_ids 中"
            )
        return self


class DecisionVerificationResult(_AgentModel):
    """逐题核验结果摘要；status != pass 会阻止 adopt。"""

    query_id: str = Field(min_length=1)
    status: Literal["pass", "reject", "review"]
    reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_reasons(self) -> Self:
        if any(not reason.strip() for reason in self.reasons):
            raise ValueError("核验原因不能为空")
        if self.status != "pass" and not self.reasons:
            raise ValueError("非 pass 的核验结果必须说明原因")
        return self


class DecisionThresholds(_AgentModel):
    """业务阈值：预注册的最小改善、成本和样本量要求。"""

    min_improvement_pp: float = Field(default=0, ge=0)
    max_cost_cny: float | None = Field(default=None, ge=0)
    require_ci_excludes_zero: bool = True
    min_pairs: int = Field(default=1, ge=1)
    max_regressed_queries: int | None = Field(default=None, ge=0)


class FailureAttribution(_AgentModel):
    """失败归因计数；用于区分内容策略失败与回答器/核验失败。"""

    category: Literal[
        "answerer_selection_failure",
        "content_strategy_gap",
        "verification_failure",
        "measurement_failure",
        "other",
    ]
    count: int = Field(ge=1)
    description: str = ""


class ComparisonAnalysis(_AgentModel):
    """候选 vs 基线的配对比较摘要（由确定性分析服务提供）。"""

    baseline_name: str = "baseline"
    candidate_name: str = "candidate"
    metric: str = Field(min_length=1)
    n_pairs: int = Field(ge=0)
    higher_is_better: bool | None = None
    pair_coverage: float = Field(default=1.0, ge=0, le=1)
    regressed_count: int = Field(default=0, ge=0)
    protection_failures: tuple[str, ...] = ()
    # 缺测也会阻止采纳，但不能据此声称保护指标已退化。
    protection_regressions: tuple[str, ...] = ()
    mean_delta_pp: float | None
    ci95_low_pp: float | None = None
    ci95_high_pp: float | None = None
    improved_query_ids: tuple[str, ...] = ()
    regressed_query_ids: tuple[str, ...] = ()
    evidence_status: Literal[
        "sufficient", "insufficient", "not_evaluated"
    ] = "sufficient"

    @model_validator(mode="after")
    def _validate_ci(self) -> Self:
        if not set(self.protection_regressions) <= set(self.protection_failures):
            raise ValueError("退化指标必须属于未通过的保护指标")
        if self.mean_delta_pp is None and self.evidence_status == "sufficient":
            raise ValueError("无可比样本时不可标记为充分证据")
        if (self.ci95_low_pp is None) != (self.ci95_high_pp is None):
            raise ValueError("ci95_low_pp 与 ci95_high_pp 必须同时提供")
        if (
            self.ci95_low_pp is not None
            and self.ci95_high_pp is not None
            and self.ci95_low_pp > self.ci95_high_pp
        ):
            raise ValueError("ci95_low_pp 不能大于 ci95_high_pp")
        return self

    @property
    def lower_is_better(self) -> bool:
        return self.metric == "fact_error_rate" or self.higher_is_better is False

    @property
    def improvement_pp(self) -> float | None:
        if self.mean_delta_pp is None:
            return None
        return -self.mean_delta_pp if self.lower_is_better else self.mean_delta_pp

    @property
    def improvement_interval(self) -> tuple[float, float] | None:
        if self.ci95_low_pp is None or self.ci95_high_pp is None:
            return None
        if self.lower_is_better:
            return -self.ci95_high_pp, -self.ci95_low_pp
        return self.ci95_low_pp, self.ci95_high_pp

    @property
    def ci_includes_zero(self) -> bool | None:
        if self.ci95_low_pp is None or self.ci95_high_pp is None:
            return None
        return self.ci95_low_pp <= 0 <= self.ci95_high_pp


class DecisionInput(_AgentModel):
    """⑤ 决策 Agent 的结构化输入。"""

    decision_id: str = Field(min_length=1)
    baseline_metrics: dict[str, float] = Field(default_factory=dict)
    candidate_metrics: dict[str, float] = Field(default_factory=dict)
    verification_results: tuple[DecisionVerificationResult, ...] = ()
    business_thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)
    comparison_analysis: ComparisonAnalysis
    candidate_cost_cny: float = Field(default=0.0, ge=0)
    failure_attribution: tuple[FailureAttribution, ...] = ()
    consecutive_regressions: int = Field(default=0, ge=0)


class DecisionResult(_AgentModel):
    """⑤ 决策 Agent 的输出；不改变题集，不自动宣布因果。"""

    action: Literal["adopt", "rollback", "refine", "switch_strategy"]
    reason: str = Field(min_length=1)
    next_steps: tuple[str, ...] = ()
    risk_flags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_texts(self) -> Self:
        if any(not step.strip() for step in self.next_steps):
            raise ValueError("next_steps 不能包含空字符串")
        if any(not flag.strip() for flag in self.risk_flags):
            raise ValueError("risk_flags 不能包含空字符串")
        return self


class ToolDecision(_AgentModel):
    tool_name: PageEditTool
    target_chunk_index: int = Field(ge=0)
    fact_ids: tuple[str, ...] = ()
    reasoning: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_facts(self) -> Self:
        _validate_tool_facts(self.tool_name, self.fact_ids)
        return self


__all__ = [
    "ActionPlan", "AssessmentOutcome", "ComparisonAnalysis", "DecisionInput", "DecisionResult",
    "DecisionThresholds", "DecisionVerificationResult", "DiagnosisDecision", "DiagnosisHypothesis",
    "ExpectedMetric", "FailureAttribution", "IterativeOptimizationResult", "OptimizationResult",
    "RankedAction", "RiskAssessment", "RoundDecision", "StrategyConstraints", "StrategyPlan",
    "ToolDecision", "VerificationDecision", "VersionMetrics",
]

__getattr__ = _compat_exports({
    "AssessmentOutcome": "agentgeo.page.contracts.AssessmentOutcome",
    "IterativeOptimizationResult": "agentgeo.page.contracts.IterativeOptimizationResult",
    "OptimizationResult": "agentgeo.page.contracts.OptimizationResult",
    "RoundDecision": "agentgeo.page.contracts.RoundDecision",
    "VersionMetrics": "agentgeo.page.contracts.VersionMetrics",
})
