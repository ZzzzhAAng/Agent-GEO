"""沙箱复测和决策重算共用的同题配对规则。"""
from __future__ import annotations

from collections.abc import Iterable

from agentgeo.measurement.retest.contracts import RetestJudgment, RetestObservation


def judgment_issue(judgment: RetestJudgment, metric: str) -> str | None:
    if judgment.unresolved_reason:
        return judgment.unresolved_reason
    if judgment.requires_review:
        return "judge_requires_review"
    return judgment.missing_reason(metric)


class PairIndex:
    """只按题目、重复序号和组别取样。缺失和失效的槽位仍计入计划分母。"""

    def __init__(
        self, observations: Iterable[RetestObservation], *,
        model_version: str | None, judge_version: str | None,
    ):
        self.model_version = model_version
        self.judge_version = judge_version
        self.slots = {}
        for item in observations:
            key = (item.arm, item.query_id, item.repeat)
            if key in self.slots:
                raise ValueError("同一复测槽位不能有重复最终观测")
            self.slots[key] = item

    def reason(self, item: RetestObservation, metric: str) -> str | None:
        """保留原始失败原因。未冻结版本的独立实验也须核对两组是否一致。"""
        if item.unresolved_reason:
            return item.unresolved_reason
        judgment = item.judgment
        if judgment is None:
            return "missing_judgment"
        if self.model_version and item.generated.model_version != self.model_version:
            return "model_version_mismatch"
        if self.judge_version and judgment.judge_version != self.judge_version:
            return "judge_version_mismatch"
        if issue := judgment_issue(judgment, metric):
            return issue
        if item.arm == "candidate":
            base = self.slots.get(("baseline", item.query_id, item.repeat))
            if base and base.judgment:
                if not self.model_version and base.generated.model_version != item.generated.model_version:
                    return "model_version_mismatch"
                if not self.judge_version and base.judgment.judge_version != judgment.judge_version:
                    return "judge_version_mismatch"
                if base.query_text != item.query_text or base.intent != item.intent:
                    return "query_text_mismatch"
        return None

    def judgments(
        self, *, query_id: str, text: str, intent: str, repeats: int, metric: str,
    ) -> list[tuple[RetestJudgment, RetestJudgment]]:
        """重读历史观测时也逐项复核，不能只信任已保存的标记和汇总。"""
        pairs = []
        for repeat in range(1, repeats + 1):
            before = self.slots.get(("baseline", query_id, repeat))
            after = self.slots.get(("candidate", query_id, repeat))
            if before is None or after is None:
                continue
            if any(o.query_text != text or o.intent.value != intent or self.reason(o, metric)
                   for o in (before, after)):
                continue
            pairs.append((before.judgment, after.judgment))
        return pairs
