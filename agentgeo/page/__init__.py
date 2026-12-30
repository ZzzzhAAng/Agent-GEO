"""单页实验入口。企业任务使用 agentgeo.orchestration。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.page.assessment": ("AssessmentAgent", "AssessmentEvaluator"),
    "agentgeo.page.contracts": (
        "AssessmentOutcome", "IterativeOptimizationResult", "OptimizationResult", "RoundDecision",
        "VersionMetrics", "PageMetricSnapshot", "PageOptimizationResult", "PageRoundDecision",
    ),
    "agentgeo.page.coordinator": ("IterativeOptimizationCoordinator", "RoundExecutor"),
    "agentgeo.page.master": ("MasterAgent",),
    "agentgeo.page.page_coordinator": ("PageAssessor", "PageOptimizationCoordinator"),
    "agentgeo.page.version_manager": ("VersionManager",),
})
