"""旧观测入口。只有使用旧版样本类型时才加载方舟回放兼容方法。"""
from agentgeo import _compat_exports

from .contracts import raw_response_sha256
from .sampling import SamplingPlan, SamplingWindow, VisibilityAccounting, validate_visibility

__all__ = [
    "SamplingPlan", "SamplingWindow", "VisibilityAccounting", "VisibilitySample",
    "raw_response_sha256", "validate_visibility",
]

__getattr__ = _compat_exports({
    "VisibilitySample": "agentgeo.providers.ark.LegacyVisibilitySample",
    "ArkCitation": "agentgeo.measurement.contracts.Citation",
    "ArkUsage": "agentgeo.measurement.contracts.ObservationUsage",
    "parse_ark_response": "agentgeo.providers.ark.parse_ark_response",
})
