"""兼容旧导入。实现见下列模块。"""
from agentgeo.question_bank.model_generator import (
    PROMPT_VERSION,
    DEFAULT_MODEL,
    DEFAULT_BASE_URL,
    DEFAULT_TEMPERATURE,
    DEFAULT_MAX_TOKENS,
    MAX_ATTEMPTS,
    MODEL_PRICES,
    LLMGenerationResult,
    read_api_key,
    build_deepseek_model,
    build_question_prompt,
    candidate_from_llm_payload,
    generate_question_set_with_llm,
    write_generation_artifacts,
)
from agentgeo.question_bank.validation import (
    DEFAULT_DISTRIBUTION,
    DEFAULT_SPLIT_COUNTS,
    CandidateValidationError,
    validate_llm_queries,
)

__all__ = [
    "PROMPT_VERSION",
    "DEFAULT_MODEL",
    "DEFAULT_BASE_URL",
    "DEFAULT_TEMPERATURE",
    "DEFAULT_MAX_TOKENS",
    "MAX_ATTEMPTS",
    "MODEL_PRICES",
    "LLMGenerationResult",
    "read_api_key",
    "build_deepseek_model",
    "build_question_prompt",
    "candidate_from_llm_payload",
    "generate_question_set_with_llm",
    "write_generation_artifacts",
    "DEFAULT_DISTRIBUTION",
    "DEFAULT_SPLIT_COUNTS",
    "CandidateValidationError",
    "validate_llm_queries",
]
