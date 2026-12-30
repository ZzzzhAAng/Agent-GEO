"""旧版画像初筛与回放。正式验收使用冻结实体目录和已注册指标。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from agentgeo.knowledge.profile import EntityProfile
from agentgeo.knowledge.quantities import extract_quantities, quantities_close


@dataclass(frozen=True)
class MentionResult:
    mentioned: bool
    matched_terms: tuple[str, ...]


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def target_terms(profile: EntityProfile) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            term for term in (profile.entity_name, *profile.aliases) if term.strip()
        )
    )


def detect_natural_mention(answer: str, profile: EntityProfile) -> MentionResult:
    """规范化后做子串/别名匹配；空格差异不影响（如 实体名带空格）。"""
    normalized = _normalize(answer)
    matched = tuple(
        term
        for term in target_terms(profile)
        if _normalize(term) in normalized
    )
    return MentionResult(mentioned=bool(matched), matched_terms=matched)


@dataclass(frozen=True)
class FactualityFinding:
    fact_id: str
    expected_value: str
    observed_sentence: str
    reason: str


@dataclass(frozen=True)
class FactualityResult:
    verdict: str
    checked_fact_ids: tuple[str, ...]
    findings: tuple[FactualityFinding, ...]


def _anchor_terms(attribute: str) -> tuple[str, ...]:
    """保留属性中的限定词和型号，避免用共有前缀命中另一个指标。"""
    terms: list[str] = []
    for part in re.split(r"[与和/、,()]+", _normalize(attribute)):
        if len(part) < 2 or part.isdigit():
            continue
        terms.append(part)
        for suffix in ("规模", "数量", "量"):
            if part.endswith(suffix) and len(part) > len(suffix) + 1:
                terms.append(part[:-len(suffix)])
                break
    return tuple(dict.fromkeys(terms))


def _sentences(answer: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。！？!?\n]+", answer) if part.strip()]


def evaluate_factual_accuracy(answer: str, profile: EntityProfile) -> FactualityResult:
    """返回可能矛盾；verdict = no_conflict / possible_conflict / not_evaluated。"""
    findings: list[FactualityFinding] = []
    checked: list[str] = []
    sentences = _sentences(answer)

    for fact in profile.facts:
        quantities = extract_quantities(fact.value)
        if len(quantities) != 1:
            continue
        anchors = _anchor_terms(fact.attribute)
        if not anchors:
            continue
        relevant = [
            sentence
            for sentence in sentences
            if any(anchor in _normalize(sentence) for anchor in anchors)
        ]
        observed = [sentence for sentence in relevant if extract_quantities(sentence)]
        if not observed:
            continue
        checked.append(fact.fact_id)
        expected = quantities[0].value
        for sentence in observed:
            observed_values = [item.value for item in extract_quantities(sentence)]
            if any(quantities_close(value, expected) for value in observed_values):
                continue
            findings.append(
                FactualityFinding(
                    fact_id=fact.fact_id,
                    expected_value=fact.value,
                    observed_sentence=sentence,
                    reason="同一属性句中的数量与批准事实不一致",
                )
            )

    verdict = (
        "possible_conflict"
        if findings
        else ("not_evaluated" if not checked else "no_conflict")
    )
    return FactualityResult(
        verdict=verdict,
        checked_fact_ids=tuple(dict.fromkeys(checked)),
        findings=tuple(findings),
    )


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
    positive = []
    # Refuse ambiguous multi-product clauses instead of transferring an endorsement.
    for clause in re.split(r"[，,。！？!?；;\n]|但是|不过|而是|反而", final_section):
        if not detect_natural_mention(clause, profile).mentioned:
            continue
        if re.search(r"不|未|无须|避免|慎选|排除|谨慎|并非|不能", clause):
            continue
        if any(name.casefold() in clause.casefold() for other in profile.competitors
               for name in (other.name, *other.aliases) if name.strip()):
            continue
        positive.append(clause)
    terms = tuple(term for term in RECOMMENDATION_TERMS if any(term in c for c in positive))
    recommended = bool(terms)
    return RecommendationResult(
        final_section=final_section,
        final_mentioned=mention.mentioned,
        matched_terms=terms,
        recommended=recommended,
        target_cited=target_cited,
        supported_recommendation=recommended and target_cited,
    )
