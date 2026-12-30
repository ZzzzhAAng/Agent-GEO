"""兼容旧导入。实现见下列模块。"""
from agentgeo.question_bank.contracts import METRIC_ROLES
from agentgeo.question_bank.generator import generate_question_set, save_question_set_candidate

__all__ = [
    "METRIC_ROLES",
    "generate_question_set",
    "save_question_set_candidate",
]
