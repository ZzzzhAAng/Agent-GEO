"""可复用的测量、冻结语料检索、回答观测与实体差距诊断。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.measurement.contracts": (
        "Citation", "ObservationUsage", "VisibilitySample", "raw_response_sha256",
    ),
    "agentgeo.measurement.sampling.plan": ("SamplingPlan", "SamplingWindow"),
    "agentgeo.measurement.sampling.accounting": ("VisibilityAccounting", "validate_visibility"),
    "agentgeo.measurement.metrics.paired": (
        "MeasurementDataError", "SampleObservation", "canonicalize_observations", "citation_metric",
        "mention_metric", "paired_comparison", "question_weighted_summary",
    ),
    "agentgeo.measurement.retrieval.corpus": (
        "CorpusChunk", "CorpusDocument", "FrozenCorpus", "RetrievalConfig", "build_frozen_corpus",
    ),
    "agentgeo.measurement.retrieval.search": (
        "RetrievalHit", "RetrievalResult", "SupportOccurrence", "find_value_occurrences",
        "retrieve",
    ),
    "agentgeo.measurement.evidence.text": ("render_asset_text",),
    "agentgeo.measurement.evidence.observation": (
        "ClaimParseError", "ClaimPolarity", "ClaimQuantifier", "ObservedAnswer", "ObservedClaim",
        "parse_claim_extraction",
    ),
    "agentgeo.measurement.evidence.parsing": (
        "AssessmentLike", "ClaimObservationLike", "EvidenceParsingService", "ParsedEvidence",
    ),
    "agentgeo.measurement.diagnosis.contracts": (
        "DiagnosisResult", "DiagnosisStatus", "EntityGap", "GapCategory", "GapEvidence",
        "GapEvidenceKind",
    ),
    "agentgeo.measurement.diagnosis.gaps": ("diagnose_answer",),
    "agentgeo.measurement.retest.contracts": (
        "GeneratedAnswer", "MetricCounts", "RetestApproval", "RetestAttemptRecord", "RetestConfig",
        "RetestIndexSummary", "RetestIntentComparison", "RetestJudgment", "RetestMetricCell",
        "RetestMetricSpec", "RetestObservation", "RetestRunResult", "RetestRunStatus",
        "RetestUnresolved",
    ),
})
