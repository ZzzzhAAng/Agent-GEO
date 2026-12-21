"""评估规则 3：批准事实 vs 回答文本的数值矛盾（保守启发式）。

只对“单数量”的批准事实做数量一致性检查；检测到回答句包含属性锚点
且出现与批准值不一致的数量时，记为 possible_conflict。找不到相关句时
不会妄下结论（not_evaluated）。不是终局人工审核。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..contracts import EntityProfile
from ..number_utils import quantities_close, extract_quantities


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


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def _anchor_terms(attribute: str) -> tuple[str, ...]:
    normalized = _normalize(attribute)
    terms: list[str] = []
    for part in re.split(r"[与和/、,，()（）]+", normalized):
        for token in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", part):
            if len(token) >= 2:
                terms.append(token)
            for suffix in ("规模", "数量", "量"):
                if token.endswith(suffix) and len(token) > len(suffix) + 1:
                    terms.append(token[: -len(suffix)])
    # “3D/2D” 过于泛化：它们会与别的属性（3D 资产 vs 3D 场景）串台，不作为锚点。
    return tuple(
        dict.fromkeys(
            term for term in terms if len(term) >= 2 and term not in {"3d", "2d"}
        )
    )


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
