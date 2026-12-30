"""独立核验与凭据。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.core.models": ("VerificationDecision",),
    "agentgeo.optimization.verification.verifier": ("EntityGroupVerifier",),
    "agentgeo.optimization.verification.contracts": (
        "GroupSemanticVerifier", "GroupVerificationResult",
    ),
})
