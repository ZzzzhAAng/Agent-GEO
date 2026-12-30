"""兼容旧核验入口，候选授权由执行和核验共用。"""
from agentgeo.optimization.candidate_access import model_inputs, require_candidate_access

__all__ = ["model_inputs", "require_candidate_access"]
