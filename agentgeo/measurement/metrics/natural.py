"""自然基线、有效样本与可判定分母、按意图和逐题覆盖率。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Literal

from agentgeo.knowledge import EntityOptimizationTask
from agentgeo.knowledge.resolution import resolve_subject, target_mention
from agentgeo.projects import MetricPlan, MetricSpec

from ..evidence.claim_checks import check_target_claims
from ..evidence.observation import ObservedAnswer, claim_is_grounded
from ..sampling.plan import SamplingPlan
from .policy import NATURAL_JUDGE_VERSION, NATURAL_METRICS


@dataclass(frozen=True)
class NaturalMetrics:
    """只读取开发任务和已冻结的覆盖门槛，独立于项目状态及渠道客户端。"""

    task: EntityOptimizationTask
    entity_id: str
    measurement_mode: Literal["sandbox", "natural"]
    sampling: SamplingPlan | None
    min_valid_rate: float
    min_decidable_rate: float
    min_valid_per_query: int

    def baseline(self, answers: tuple[ObservedAnswer, ...]) -> dict:
        mapping = {
            q.query_id: (q.text, c.intent.value)
            for c in self.task.intent_clusters for q in c.queries
        }
        if len({a.answer_id for a in answers}) != len(answers):
            raise ValueError("重复原答 ID")
        counts = Counter(a.query_id for a in answers)
        if set(counts) != set(mapping) or set(counts.values()) != {self.task.measurement_plan.repeats}:
            raise ValueError("每道开发题须提供冻结次数的原答，失败样本也要记录")
        summary = defaultdict(Counter)
        for answer in answers:
            text, intent = mapping[answer.query_id]
            if text != answer.query_text:
                raise ValueError("原答与题目正文不匹配")
            for claim in answer.claims:
                subjects = set(claim.subject_candidate_entity_ids)
                if claim.subject_entity_id:
                    subjects.add(claim.subject_entity_id)
                resolved = resolve_subject(claim.subject_text, self.task.snapshot.catalog)
                if subjects and subjects != resolved:
                    raise ValueError("断言中的主体与冻结实体不一致")
                if not set(claim.cited_source_ids) <= set(answer.cited_source_ids):
                    raise ValueError("断言引用了原答未提供的来源")
            summary[intent]["total"] += 1
            if answer.status == "ok":
                summary[intent]["valid"] += 1
                mentioned = target_mention(answer.answer_text, self.task.snapshot.catalog, self.entity_id)
                if mentioned is None:
                    summary[intent]["ambiguous_mentions"] += 1
                else:
                    summary[intent]["decidable_mentions"] += 1
                    summary[intent]["mentions"] += int(mentioned)
        return {key: dict(counts) for key, counts in summary.items()}

    def _natural_metric(self, spec: MetricSpec, answers: tuple[ObservedAnswer, ...],
                        queries: dict[str, str]) -> dict:
        key = spec.metric_id
        result = {"status": "unsupported", "numerator": 0, "denominator": 0, "value": None,
                  "by_intent": {}, "review_answer_ids": [], "reasons": []}
        if key not in NATURAL_METRICS:
            return result
        catalog = self.task.snapshot.catalog
        facts = self.task.facts_for_generation()
        covered = Counter()
        valid = Counter()
        rows = {intent.value: Counter(valid=0, decidable=0, numerator=0, denominator=0)
                for intent in spec.intent_scope}
        for answer in answers:
            intent = queries[answer.query_id]
            if intent not in rows:
                continue
            row = rows[intent]
            row["total"] += 1
            if answer.status != "ok":
                continue
            valid[answer.query_id] += 1
            row["valid"] += 1
            if key == "target_mention":
                mention = target_mention(answer.answer_text, catalog, self.entity_id)
                numerator, denominator = int(mention is True), int(mention is not None)
                pending = mention is None
            else:
                if answer.extractor_version == "mention-only-v1":
                    result["status"] = "not_evaluated"
                    return result
                checks = check_target_claims(answer, catalog, self.entity_id, facts)
                numerator = sum(c.verdict == "conflict" for c in checks)
                denominator = sum(c.verdict != "review" for c in checks)
                pending = any(c.verdict == "review" for c in checks)
            if pending:
                result["review_answer_ids"].append(answer.answer_id)
            if denominator and not pending:
                covered[answer.query_id] += 1
                row["decidable"] += 1
            row["numerator"] += numerator
            row["denominator"] += denominator
            result["numerator"] += numerator
            result["denominator"] += denominator
        for intent, row in rows.items():
            if row["valid"] < row["total"] * self.min_valid_rate:
                result["reasons"].append(f"valid_rate:{intent}")
            if not row["valid"] or row["decidable"] < row["valid"] * self.min_decidable_rate:
                result["reasons"].append(f"decidable_rate:{intent}")
            result["by_intent"][intent] = dict(row)
        for query_id, intent in queries.items():
            if intent in rows and valid[query_id] < self.min_valid_per_query:
                result["reasons"].append(f"valid_count:{query_id}")
            if intent in rows and not covered[query_id]:
                result["reasons"].append(f"no_decidable_answers:{query_id}")
        if result["reasons"] or not result["denominator"]:
            result["status"] = "requires_review" if result["review_answer_ids"] else "insufficient_data"
        else:
            result["status"] = "evaluated"
            result["value"] = result["numerator"] / result["denominator"]
        return result

    def quality(self, answers: tuple[ObservedAnswer, ...], metrics: MetricPlan | None = None) -> dict:
        """按意图检查采集和判定覆盖率，避免总体均值掩盖单题失败。"""
        summary = self.baseline(answers)
        queries = {q.query_id: c.intent.value for c in self.task.intent_clusters for q in c.queries}
        valid = Counter()
        decidable = Counter()
        reasons = []
        needs_review = []
        catalog = self.task.snapshot.catalog
        scored = set()
        if self.measurement_mode == "natural" and metrics:
            scored = {intent.value for spec in (metrics.primary_metric, *metrics.protection_metrics)
                      for intent in spec.intent_scope}
        for answer in answers:
            if answer.status != "ok":
                continue
            valid[answer.query_id] += 1
            if any(c.requires_review or c.confidence < 0.75 or not claim_is_grounded(c, catalog)
                   for c in answer.claims):
                needs_review.append(answer.answer_id)
                if self.measurement_mode != "natural":
                    continue
            if queries[answer.query_id] in scored:
                # 指标范围内按各自的分母验收。其他意图保留最低提及判定检查。
                continue
            if target_mention(answer.answer_text, catalog, self.entity_id) is not None:
                decidable[answer.query_id] += 1
                row = summary[queries[answer.query_id]]
                row["decidable"] = row.get("decidable", 0) + 1
        for intent, row in summary.items():
            n = row.get("valid", 0)
            if n < row["total"] * self.min_valid_rate:
                reasons.append(f"valid_rate:{intent}")
            if intent not in scored and (not n or row.get("decidable", 0) < n * self.min_decidable_rate):
                reasons.append(f"decidable_rate:{intent}")
        for key in queries:
            if valid[key] < self.min_valid_per_query:
                reasons.append(f"valid_count:{key}")
            if queries[key] not in scored and valid[key] and not decidable[key]:
                reasons.append(f"no_decidable_answers:{key}")
        result = {"reasons": reasons, "by_intent": summary, "review_answer_ids": needs_review,
                  "mode": self.measurement_mode}
        if self.measurement_mode == "natural":
            if metrics is None or self.sampling is None:
                raise ValueError("自然观察质量检查必须提供冻结的指标计划")
            required = (metrics.primary_metric, *metrics.protection_metrics)
            result["judge_version"] = NATURAL_JUDGE_VERSION
            result["purpose"] = self.sampling.purpose
            result["metrics"] = scores = {
                spec.metric_id: self._natural_metric(spec, answers, queries)
                for spec in (*required, *metrics.secondary_metrics)
            }
            for spec in required:
                status = scores[spec.metric_id]["status"]
                if status != "evaluated":
                    reasons.append(f"{spec.metric_id}:{status}")
        result["passed"] = not reasons
        return result
