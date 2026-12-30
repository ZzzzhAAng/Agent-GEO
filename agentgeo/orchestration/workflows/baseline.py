"""样本导入、用量登记、基线质量与独立后续观察。"""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Sequence

from pydantic import TypeAdapter

from agentgeo.agents import ClaimObservationAgent
from agentgeo.agents.adapters.observation import EXTRACTOR_VERSION, SYSTEM_PROMPT as EXTRACTION_PROMPT
from agentgeo.core import MeasurementPhase, MeasurementSample, sha256_text
from agentgeo.knowledge import EntityAction
from agentgeo.llm import BudgetExceeded
from agentgeo.measurement import ObservedAnswer
from agentgeo.measurement.contracts import VisibilitySample
from agentgeo.measurement.sampling import validate_visibility
from agentgeo.projects import BudgetUsage, ProjectTaskState as State, TaskDocument, TaskTransitionError

from ..context import AgentType, WorkflowContext, encode_json
from ..scope import EntityRunScope


_VISIBILITY = TypeAdapter(tuple[VisibilitySample, ...])
_SAMPLES = TypeAdapter(tuple[MeasurementSample, ...])
_ANSWERS = TypeAdapter(tuple[ObservedAnswer, ...])


def has_pending_import(doc: TaskDocument) -> bool:
    if doc.task.state == State.MEASURING:
        return "samples" in doc.artifacts or "visibility_samples" in doc.artifacts
    return doc.task.state == State.OBSERVING and "visibility_followup" in doc.artifacts


def load_answers(doc: TaskDocument) -> tuple[ObservedAnswer, ...]:
    return _ANSWERS.validate_json(doc.artifacts["answers"])


async def resume_import(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope) -> TaskDocument:
    """只从入库检查点取样。已登记派发但未提交结果的调用必须先核账。"""
    followup = doc.task.state == State.OBSERVING
    if scope.measurement_mode == "natural":
        return await import_visibility(ctx, doc, scope, samples=None, followup=followup)
    return await import_samples(ctx, doc, scope, samples=None, baseline_usage=None)


async def import_samples(
    ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *,
    samples: Sequence[MeasurementSample] | None, baseline_usage: BudgetUsage | None,
) -> TaskDocument:
    """提取已入库样本的断言，不重新请求渠道。"""
    plan = doc.task.plan.plan
    scope.validate_plan(plan)
    if scope.measurement_mode != "sandbox":
        raise ValueError("自然任务请使用 prepare_visibility")
    if ctx.models.get(AgentType.DIAGNOSIS) is None:
        raise ValueError("原始样本需要配置断言抽取模型")
    resume = samples is None
    if samples is None:
        if doc.task.state != State.MEASURING or "samples" not in doc.artifacts:
            raise TaskTransitionError("没有已入库的原始样本可恢复")
        samples = _SAMPLES.validate_json(doc.artifacts["samples"])
    queries = {q.query_id: q.text for q in plan.queries.development_queries()}
    expected = {key: scope.task.measurement_plan.repeats for key in queries}
    if (Counter(s.query_id for s in samples) != expected
            or len({s.request_id for s in samples}) != len(samples)
            or len({(s.query_id, s.pair_id) for s in samples}) != len(samples)
            or len({s.prompt_version for s in samples}) != 1
            or len({s.group_id for s in samples}) != 1
            or any(s.phase != MeasurementPhase.BASELINE or s.run_id != scope.run_id
                   or s.query_version != plan.queries.version or s.model_version != plan.channel.model_id
                   for s in samples)):
        raise ValueError("基线样本不属于该轮冻结的开发题、模型或采样槽位")
    if not resume:
        doc = ctx.save(doc, State.MEASURING, "samples_imported", usage=baseline_usage, artifacts={
            "samples": _SAMPLES.dump_json(tuple(samples)).decode(),
        })
    rows = []
    for s in samples:
        sources = {a.label: a.document_id for a in s.source_map}
        rows.append(ObservedAnswer(
            answer_id=s.request_id, query_id=s.query_id, query_text=queries[s.query_id],
            status=s.status, answer_text=s.answer, error=s.error,
            cited_source_ids=tuple(dict.fromkeys(sources[label] for label in s.cited_labels)),
            extractor_version="pending",
        ))
    return await _extract(ctx, doc, scope, rows)


async def import_visibility(
    ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, *,
    samples: Sequence[VisibilitySample] | None, followup: bool,
) -> TaskDocument:
    task_id = doc.task.task_id
    plan = doc.task.plan.plan
    scope.validate_plan(plan)
    if scope.measurement_mode != "natural" or not scope.sampling:
        raise ValueError("沙箱任务不能导入自然观测")
    if not doc.task.channel_verified:
        raise TaskTransitionError("渠道尚未验证")
    readonly = scope.task.allowed_actions == {EntityAction.OBSERVE}
    model = ctx.models.get(AgentType.DIAGNOSIS)
    mention_only = model is None
    if mention_only and (not readonly or plan.metrics.primary_metric.metric_id != "target_mention"
                         or plan.metrics.protection_metrics):
        raise ValueError("仅只读提及任务可省略断言抽取模型")
    mode = "mention_only" if mention_only else "claims"
    model_id = getattr(model, "model", None)
    if model is not None and (not isinstance(model_id, str) or not model_id.strip()):
        raise ValueError("断言抽取模型须声明可冻结的模型标识")
    if scope.sampling.extractor_model and scope.sampling.extractor_model != model_id:
        raise ValueError("抽取模型与采样计划不一致")
    # 仅记录无凭据的配置摘要，防止复测更换提示词、抽取版本或模型参数。
    fingerprint = sha256_text(encode_json({
        "mode": mode, "model": model_id,
        "version": "mention-only-v1" if mention_only else EXTRACTOR_VERSION,
        "prompt": "" if mention_only else sha256_text(EXTRACTION_PROMPT),
        "params": {key: value for key in ("temperature", "max_tokens")
                   if isinstance(value := getattr(model, key, None), (int, float))},
    }))
    resume = samples is None
    if (followup or resume) and (
        doc.artifacts.get("extraction_mode") != mode
        or doc.artifacts.get("extractor_model") != (model_id or "")
        or doc.artifacts.get("extractor_fingerprint") != fingerprint
        or (followup and json.loads(doc.artifacts["quality"]).get("judge_version") != scope.judge_version)
    ):
        raise ValueError("观察复测不得更改抽取方式、模型或判分版本")
    key = "visibility_followup" if followup else "visibility_samples"
    if samples is None:
        if not has_pending_import(doc) or key not in doc.artifacts:
            raise TaskTransitionError("没有已入库的自然观测可恢复")
        raw = doc.artifacts[key]
    else:
        raw = _VISIBILITY.dump_json(tuple(samples))
    rows = _VISIBILITY.validate_json(raw)
    previous = _VISIBILITY.validate_json(doc.artifacts["visibility_samples"]) if followup else ()
    accounting = validate_visibility(
        rows, plan=plan, task_id=task_id, run_id=scope.run_id, repeats=scope.task.measurement_plan.repeats,
        require_cost=plan.budget.max_cost_cny is not None or scope.task.budget.max_cost_cny is not None,
        previous=previous, sampling=scope.sampling,
    )
    if resume:
        if accounting.unresolved:
            raise TaskTransitionError("已入库样本的用量需要核账")
        return await _extract(ctx, doc, scope, [s.as_observation() for s in rows], rows, followup=followup)
    artifacts = {key: _VISIBILITY.dump_json(rows).decode(), f"{key}_accounting": encode_json({
        "unresolved": accounting.unresolved, "unpriced": accounting.unpriced,
        "purpose": scope.sampling.purpose, "batch_id": rows[0].batch_id,
    })}
    if accounting.unresolved:
        return ctx.save(doc, State.BLOCKED, "visibility_reconciliation_required",
                          usage=accounting.usage, artifacts=artifacts,
                          details={"unresolved_samples": str(len(accounting.unresolved))})
    if not followup:
        artifacts.update(extraction_mode=mode, extractor_model=model_id or "", extractor_fingerprint=fingerprint)
    doc = ctx.save(doc, State.OBSERVING if followup else State.MEASURING,
                     "visibility_imported", usage=accounting.usage, artifacts=artifacts)
    return await _extract(ctx, doc, scope, [s.as_observation() for s in rows], rows, followup=followup)


async def _extract(ctx: WorkflowContext, doc, scope, rows, visibility=(), *, followup=False):
    if doc.task.state != (State.OBSERVING if followup else State.MEASURING):
        return doc
    budget = ctx.tracker(doc, scope)
    if budget is None:
        return ctx.save(doc, State.BUDGET_EXHAUSTED, "budget_exhausted")
    model = ctx.models.get(AgentType.DIAGNOSIS)
    observer = ClaimObservationAgent(model, budget) if model is not None else None
    answers = []
    doc = ctx.start(doc, "followup_extraction" if followup else "claim_extraction")
    failure = None
    try:
        for i, row in enumerate(rows):
            if scope.deadline and datetime.now(timezone.utc) >= scope.deadline:
                raise TimeoutError("已过截止时间")
            if observer is None:
                answers.append(row)
                continue
            spent = budget.snapshot()
            if row.status == "ok" and (spent.model_calls_used >= spent.max_model_calls
                                       or spent.tokens_used >= spent.max_tokens):
                raise BudgetExceeded("claim_extraction", 0, 1, 0)
            timeout = (scope.deadline - datetime.now(timezone.utc)).total_seconds() if scope.deadline else None
            async with asyncio.timeout(timeout):
                answer = await observer.extract(
                    answer_id=row.answer_id, query_id=row.query_id, query_text=row.query_text,
                    answer_text=row.answer_text, status=row.status, error=row.error,
                    cited_source_ids=row.cited_source_ids, catalog=scope.task.snapshot.catalog,
                )
            answers.append(visibility[i].bind_citations(answer) if visibility else answer)
            if budget.requires_reconciliation:
                raise RuntimeError("需人工核账")
        summary = scope.baseline(tuple(answers))
    except Exception as exc:
        failure = exc
    used = budget.snapshot()
    usage = BudgetUsage(model_calls=used.model_calls_used, unclassified_tokens=used.tokens_used,
                        cost_cny=used.cost_used_cny)
    if used.tokens_used > used.max_tokens or (used.max_cost_cny is not None and used.cost_used_cny > used.max_cost_cny):
        return ctx.save(doc, State.BUDGET_EXHAUSTED, "extraction_over_budget", usage=usage)
    if failure is not None:
        state = State.BUDGET_EXHAUSTED if isinstance(failure, BudgetExceeded) else State.BLOCKED
        return ctx.save(doc, state, "extraction_failed", usage=usage,
                          details={"error": type(failure).__name__})
    if followup:
        return record_observation(ctx, doc, scope, answers, usage)
    return ctx.save(doc, State.ANALYZED, "baseline_recorded", usage=usage, artifacts={
        "answers": _ANSWERS.dump_json(tuple(answers), round_trip=True).decode(),
        "baseline": encode_json(summary),
    })


def record_answers(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope, answers, baseline_usage):
    if scope.measurement_mode == "natural":
        raise TaskTransitionError("自然任务必须导入完整的原始观测样本")
    if "samples" in doc.artifacts:
        raise TaskTransitionError("原始样本已入库，不能改用另一组原答")
    if answers is None:
        raise ValueError("首次测量须提供开发题原答")
    raw = _ANSWERS.dump_json(tuple(answers), round_trip=True)
    summary = scope.baseline(_ANSWERS.validate_json(raw))
    if doc.task.state == State.APPROVED:
        doc = ctx.save(doc, State.MEASURING, "measurement_started")
    doc = ctx.save(doc, State.ANALYZED, "baseline_recorded", artifacts={
        "answers": raw.decode(), "baseline": encode_json(summary),
    }, usage=baseline_usage)
    return doc


def check_quality(ctx: WorkflowContext, doc: TaskDocument, scope: EntityRunScope):
    quality = scope.quality(load_answers(doc), doc.task.plan.plan.metrics)
    if not quality["passed"]:
        return ctx.save(doc, State.BLOCKED, "measurement_quality_failed",
                          artifacts={"quality": encode_json(quality)})
    return ctx.save(doc, State.DIAGNOSING, "diagnosis_started",
                     artifacts={"quality": encode_json(quality)})


def finish(ctx: WorkflowContext, doc, scope):
    """单批次只读任务单独结案，不允许历史回放继续接入正式后续批次。"""
    if doc.task.state != State.OBSERVING or not scope.sampling or scope.sampling.followup:
        return doc
    replay = scope.sampling.purpose == "historical_replay"
    result_key = "historical_replay" if replay else "natural_metrics"
    quality = json.loads(doc.artifacts["quality"])
    if not quality["passed"] or quality["judge_version"] != scope.judge_version:
        raise TaskTransitionError("基线指标不满足冻结的判分要求")
    return ctx.save(doc, State.REPORTED, f"{result_key}_completed", artifacts={
        result_key: encode_json({"purpose": scope.sampling.purpose, "judge_version": scope.judge_version,
                           "baseline": quality["metrics"]}),
    })


def record_observation(ctx: WorkflowContext, doc, scope, answers, usage):
    old = load_answers(doc)
    if {a.answer_id for a in old} & {a.answer_id for a in answers}:
        raise ValueError("观察复测不能重复使用原答")
    raw = _ANSWERS.dump_json(tuple(answers), round_trip=True)
    quality = scope.quality(_ANSWERS.validate_json(raw), doc.task.plan.plan.metrics)
    artifacts = {"followup": raw.decode(), "natural_observation": encode_json(quality["by_intent"]),
                 "followup_quality": encode_json(quality)}
    if scope.measurement_mode == "natural" and quality["passed"]:
        baseline = json.loads(doc.artifacts["quality"])
        if not baseline.get("passed") or baseline.get("judge_version") != quality["judge_version"]:
            raise TaskTransitionError("基线无有效判分或判分口径不一致")
        artifacts["natural_metrics"] = encode_json({
            "purpose": quality["purpose"], "judge_version": quality["judge_version"],
            "baseline": baseline["metrics"], "followup": quality["metrics"],
        })
    return ctx.save(doc, State.REPORTED if quality["passed"] else State.BLOCKED,
                      "natural_observation" if quality["passed"] else "observation_quality_failed",
                      artifacts=artifacts, usage=usage)
