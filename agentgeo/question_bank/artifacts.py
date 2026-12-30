"""保存问集候选、原始尝试及用量清单。路径由调用方指定。"""
from __future__ import annotations

import json
from pathlib import Path

from agentgeo.core import TokenUsage
from agentgeo.llm.base import sum_token_usage
from agentgeo.llm.deepseek import PRICING_NOTE, pricing_for

from .generator import save_question_set_candidate
from .model_generator import LLMGenerationResult, PROMPT_VERSION


def _accounting(result: LLMGenerationResult, model_name: str) -> dict:
    usage = sum_token_usage(
        TokenUsage.model_validate(item["usage"]) if item.get("usage") is not None else None
        for item in result.attempts
    )
    pricing = pricing_for(model_name)
    cost = None
    if any(item.get("model") and item["model"] != model_name for item in result.attempts):
        status, note = "model_mismatch", "响应模型与指定模型不一致，须核对实际计费模型"
    elif usage.prompt_tokens is None or usage.completion_tokens is None:
        status, note = "usage_incomplete", "输入或输出用量不完整，费用待核对"
    elif pricing is None:
        status, note = "unpriced", "未配置该模型的价格"
    else:
        cost = pricing.estimate_usage(usage)
        status, note = "estimated", PRICING_NOTE
    return {
        "total_input_tokens": usage.prompt_tokens,
        "total_output_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "estimated_cost_cny": str(cost) if cost is not None else None,
        "cost_status": status,
        "pricing_note": note,
    }


def write_generation_artifacts(
    result: LLMGenerationResult,
    *,
    candidate_path: Path,
    raw_path: Path,
    manifest_path: Path,
    model_name: str,
    api_key_line: int = 1,
) -> None:
    save_question_set_candidate(result.candidate, candidate_path)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(
        json.dumps(
            {
                "prompt_version": PROMPT_VERSION,
                "system_prompt": result.system_prompt,
                "user_prompt": result.user_prompt,
                "attempts": list(result.attempts),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    manifest = {
        "generation_version": "m5.4b-llm-question-set-v1",
        "prompt_version": PROMPT_VERSION,
        "model": model_name,
        "api_key_line": api_key_line,
        "candidate_status": result.candidate.status,
        "attempts": len(result.attempts),
        "valid": True,
        **_accounting(result, model_name),
        "question_set_version": result.candidate.question_set_version,
        "n": result.candidate.n,
        "intent_counts": result.candidate.intent_counts,
        "split_counts": result.candidate.split_counts,
        "checks": result.candidate.checks,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
