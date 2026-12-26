"""评估规则 1：目标实体自然提及（实体名 + 别名）。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..contracts import EntityProfile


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
