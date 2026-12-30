"""按意图诊断实体缺口与确定性证据。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.measurement.diagnosis.contracts": (
        "GapCategory", "GapEvidenceKind", "GapEvidence", "EntityGap", "DiagnosisStatus",
        "DiagnosisResult",
    ),
    "agentgeo.measurement.diagnosis.gaps": ("diagnose_answer",),
})
