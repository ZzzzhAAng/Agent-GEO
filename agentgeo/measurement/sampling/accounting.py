"""核对开发题槽位、采样身份、指纹和用量。"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from agentgeo.measurement.contracts import VisibilitySample
from agentgeo.projects import BudgetUsage, TaskPlan

from .plan import SamplingPlan


@dataclass(frozen=True)
class VisibilityAccounting:
    usage: BudgetUsage
    unresolved: dict[str, list[str]]
    unpriced: tuple[str, ...]


def validate_visibility(samples: tuple[VisibilitySample, ...], *, plan: TaskPlan, task_id: str,
                        run_id: str, repeats: int, require_cost: bool,
                        sampling: SamplingPlan, previous: tuple[VisibilitySample, ...] = ()) -> VisibilityAccounting:
    """核对自然观测身份及计费。不将历史未知来源位置转换成模拟来源。"""
    questions = {q.query_id: q for q in plan.queries.development_queries()}
    channel = plan.channel
    slots = Counter((s.query_id, s.repeat) for s in samples)
    if slots != Counter((q, n) for q in questions for n in range(1, repeats + 1)):
        raise ValueError("自然观测必须逐一覆盖开发题与冻结重复次数")
    formal = sampling.purpose == "formal"
    window = sampling.followup if previous else sampling.baseline
    if previous and not window:
        raise ValueError("该计划没有独立的后续观察批次")
    for field in ("sample_id", "raw_ref", "raw_sha256"):
        ids = [getattr(s, field) for s in (*previous, *samples) if getattr(s, field)]
        if len(set(ids)) != len(ids):
            raise ValueError(f"自然观测重复使用 {field}")
    seen = set()
    for sample in (*previous, *samples):
        identities = {sample.request_id, sample.response_id} - {""}
        if seen & identities:
            raise ValueError("自然观测重复使用请求或响应身份")
        seen.update(identities)
    latest = max((s.received_at for s in previous), default=None)
    usage = BudgetUsage()
    unresolved = {}
    unpriced = []
    for s in samples:
        q = questions[s.query_id]
        if formal:
            if not all((s.channel_id, s.configuration_version, s.query_version, s.search_mode,
                        s.raw_ref, s.raw_sha256, s.response_id or s.request_id)):
                raise ValueError("正式观测必须携带完整渠道配置、问集版本、原始响应身份、存档引用与指纹")
            if not window or s.batch_id != window.batch_id or not window.starts_at <= s.received_at < window.ends_at:
                raise ValueError("观测不属于本次冻结的批次或采样窗口")
        if (s.task_id != task_id or s.run_id != run_id or s.split != "development"
                or s.intent != q.intent or s.query_text != q.text or s.provider != channel.provider
                or s.requested_model != channel.model_id or s.returned_model not in ("", channel.model_id)
                or s.channel_id not in (None, channel.channel_id)
                or s.configuration_version not in (None, channel.configuration_version)
                or s.query_version not in (None, plan.queries.version)
                or s.search_mode not in (None, channel.search_mode)
                or (latest and s.received_at <= latest)):
            raise ValueError("自然观测与冻结任务、时间、渠道、模型或题文不一致")
        if not s.web_search_called and (s.web_search_items or s.usage.web_search_requests or s.search_queries):
            raise ValueError("联网调用次数与联网信号不一致")
        if s.status == "ok":
            if not s.returned_model or not (s.response_id or s.request_id):
                raise ValueError("有效自然回答必须提供模型与响应或请求 ID")
            if channel.search_mode != "auto" and (channel.search_mode == "required") != s.web_search_called:
                raise ValueError("联网信号与冻结策略不符")
        counts = s.usage
        unknown = []
        missing_cost = s.estimated_cost_cny is None and not s.zero_usage_confirmed
        if missing_cost:
            unpriced.append(s.sample_id)
            if require_cost:
                unknown.append("cost_cny")
        if s.web_search_called and not (counts.web_search_requests or s.web_search_items):
            unknown.append("web_searches")
        if not s.zero_usage_confirmed and not (counts.total_tokens or (counts.input_tokens and counts.output_tokens)):
            unknown.append("tokens")
        if unknown:
            unresolved[s.sample_id] = unknown
        usage = usage.add(BudgetUsage(
            model_calls=1, prompt_tokens=counts.input_tokens, completion_tokens=counts.output_tokens,
            unclassified_tokens=max(0, counts.total_tokens - counts.input_tokens - counts.output_tokens),
            web_searches=max(counts.web_search_requests, s.web_search_items, int(s.web_search_called)),
            cost_cny=s.estimated_cost_cny or Decimal(0),
            incomplete_fields=tuple(sorted(set(unknown) | ({"cost_cny"} if missing_cost else set()))),
        ))
    return VisibilityAccounting(usage, unresolved, tuple(unpriced))
