"""评估规则 2：有依据推荐（最终段 + 推荐词 + 目标名 + 目标引用）。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..contracts import EntityProfile
from .natural_mention import detect_natural_mention

RECOMMENDATION_TERMS = ("推荐", "建议选择", "首选", "优先考虑", "适合", "建议")
_FINAL_MARKERS = ("最终答案", "最终建议", "最终结论", "结论", "总结", "综上")


@dataclass(frozen=True)
class RecommendationResult:
    final_section: str
    final_mentioned: bool
    matched_terms: tuple[str, ...]
    recommended: bool
    target_cited: bool
    supported_recommendation: bool


def extract_final_section(answer: str, *, max_chars: int = 1200) -> str:
    """优先取最后一个最终答案标记之后的段落；否则回退到最后一个非空段。"""
    positions = [answer.rfind(marker) for marker in _FINAL_MARKERS]
    positions = [index for index in positions if index >= 0]
    if positions:
        return answer[max(positions) :][:max_chars].strip()
    paragraphs = [item.strip() for item in re.split(r"\n\s*\n", answer) if item.strip()]
    if paragraphs:
        return paragraphs[-1][-max_chars:].strip()
    return answer[-max_chars:].strip()


def evaluate_recommendation(
    answer: str,
    profile: EntityProfile,
    *,
    target_cited: bool,
    max_chars: int = 1200,
) -> RecommendationResult:
    final_section = extract_final_section(answer, max_chars=max_chars)
    mention = detect_natural_mention(final_section, profile)
    terms = tuple(term for term in RECOMMENDATION_TERMS if term in final_section)
    recommended = mention.mentioned and bool(terms)
    return RecommendationResult(
        final_section=final_section,
        final_mentioned=mention.mentioned,
        matched_terms=terms,
        recommended=recommended,
        target_cited=target_cited,
        supported_recommendation=recommended and target_cited,
    )
