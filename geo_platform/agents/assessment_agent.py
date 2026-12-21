"""测量子 Agent：把当前内容交给固定候选评估器并返回统一结果。"""
from __future__ import annotations

from typing import Protocol

from geo_platform.core import (
    CompetitorSnapshot,
    ContentVersion,
    MeasurementPhase,
    QueryItem,
)

from .contracts import AssessmentOutcome


class AssessmentEvaluator(Protocol):
    async def assess(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        competitors: tuple[CompetitorSnapshot, ...],
        phase: MeasurementPhase,
    ) -> AssessmentOutcome: ...


class AssessmentAgent:
    def __init__(self, evaluator: AssessmentEvaluator):
        self._evaluator = evaluator

    async def assess(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        competitors: tuple[CompetitorSnapshot, ...],
        phase: MeasurementPhase,
    ) -> AssessmentOutcome:
        outcome = await self._evaluator.assess(
            query=query,
            target=target,
            competitors=competitors,
            phase=phase,
        )
        if not isinstance(outcome, AssessmentOutcome):
            raise TypeError("评估器必须返回 AssessmentOutcome")
        return outcome
