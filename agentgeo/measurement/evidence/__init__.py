"""回答、断言和来源证据。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.measurement.evidence.claim_checks": ("ClaimCheck", "check_target_claims"),
    "agentgeo.measurement.evidence.fact_binding": (
        "FactMatch", "bind_fact", "validate_product_evidence",
    ),
    "agentgeo.measurement.evidence.text": ("render_asset_text",),
    "agentgeo.measurement.evidence.observation": (
        "ClaimPolarity", "ClaimQuantifier", "ClaimParseError", "ObservedClaim", "claim_is_grounded",
        "ObservedAnswer", "parse_claim_extraction",
    ),
    "agentgeo.measurement.evidence.parsing": (
        "AssessmentLike", "ClaimObservationLike", "ParsedEvidence", "EvidenceParsingService",
    ),
})
