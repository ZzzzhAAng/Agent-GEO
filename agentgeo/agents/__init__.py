from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.agents.contracts": (
        "ActionPlan", "ComparisonAnalysis", "DecisionInput", "DecisionResult", "DecisionThresholds",
        "DecisionVerificationResult", "DiagnosisDecision", "DiagnosisHypothesis", "ExpectedMetric",
        "FailureAttribution", "RankedAction", "RiskAssessment", "StrategyConstraints",
        "StrategyPlan", "ToolDecision",
    ),
    "agentgeo.core.models": ("VerificationDecision",),
    "agentgeo.agents.adapters.observation": ("ClaimObservationAgent",),
    "agentgeo.agents.adapters.group_verification": ("ModelGroupSemanticVerifier",),
    "agentgeo.agents.adapters.retrieval_answerer": ("RetrievalAnswerer",),
    "agentgeo.agents.decision": ("DecisionAgent",),
    "agentgeo.agents.diagnosis": ("DiagnosisAgent",),
    "agentgeo.agents.optimization": ("OptimizationAgent", "OptimizationAttempt"),
    "agentgeo.agents.strategy": ("StrategyPlanningAgent",),
    "agentgeo.agents.verification": ("VerificationAgent",),
    "agentgeo.orchestration.context": (
        "AgentTask", "AgentType", "ContextPermissionError", "ExecutionContext", "TaskBudget",
        "TaskResult", "TaskStatus", "TaskUsage",
    ),
    "agentgeo.orchestration.task_executor": ("SimpleTaskExecutor",),
    "agentgeo.page.contracts": (
        "AssessmentOutcome", "IterativeOptimizationResult", "OptimizationResult", "RoundDecision",
        "VersionMetrics",
    ),
    "agentgeo.page.assessment": ("AssessmentAgent", "AssessmentEvaluator"),
    "agentgeo.page.master": ("MasterAgent",),
}, {
    "PageMasterAgent": "agentgeo.page.master.MasterAgent",
})

# 保留旧版显式导入和通配导入各自的名称范围。
__all__.remove("FailureAttribution")
