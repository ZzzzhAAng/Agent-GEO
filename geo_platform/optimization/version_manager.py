"""版本选择与指标比较。"""
from __future__ import annotations

from geo_platform.agents.contracts import AssessmentOutcome, VersionMetrics
from geo_platform.core import ContentVersion, SampleStatus


class VersionManager:
    """只保留当前最佳版本；未严格改善的候选不晋升。"""

    def __init__(
        self,
        original_version: ContentVersion,
        initial_assessment: AssessmentOutcome,
    ):
        self._best_version = original_version
        self._best_assessment = initial_assessment

    @property
    def best_version(self) -> ContentVersion:
        return self._best_version

    @property
    def best_assessment(self) -> AssessmentOutcome:
        return self._best_assessment

    @property
    def metrics(self) -> VersionMetrics:
        return VersionMetrics.from_outcome(self._best_assessment)

    @staticmethod
    def _quality(outcome: AssessmentOutcome) -> tuple[int, int]:
        metrics = VersionMetrics.from_outcome(outcome)
        return (int(metrics.is_cited), int(metrics.target_mentioned))

    def consider(
        self,
        candidate_version: ContentVersion,
        after: AssessmentOutcome,
    ) -> tuple[bool, str]:
        if after.status != SampleStatus.OK:
            return False, "candidate_measurement_failed"
        candidate_quality = self._quality(after)
        best_quality = self._quality(self._best_assessment)
        if candidate_quality > best_quality:
            self._best_version = candidate_version
            self._best_assessment = after
            return True, "quality_improved"
        if candidate_quality < best_quality:
            return False, "metric_regression"
        return False, "no_improvement"

    def update_best_assessment(self, outcome: AssessmentOutcome) -> None:
        """同一版本重新测量时更新其最新指标，不改变版本内容。"""
        if outcome.status == SampleStatus.OK:
            self._best_assessment = outcome
