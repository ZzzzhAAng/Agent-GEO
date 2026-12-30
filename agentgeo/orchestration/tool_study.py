"""在相同沙箱输入上分别运行原稿、简单补齐和各单项工具，不连接外部模型。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Self

from bs4 import BeautifulSoup
from pydantic import Field, model_validator

from agentgeo.agents import OptimizationAgent
from agentgeo.core import ContractModel, sha256_text
from agentgeo.core.protocols import EntityEditTool, FactModelTool, LOCAL_EDIT_TOOLS
from agentgeo.knowledge import require_editable_asset
from agentgeo.llm import BudgetTracker
from agentgeo.llm.replay import RecordedReply as RecordedReply, Replay, ReplayModel as _ReplayModel
from agentgeo.measurement import RetrievalConfig, build_frozen_corpus
from agentgeo.measurement.metrics.tool_study import score_arm
from agentgeo.optimization import ActionBudgetCap, EntityGroupVerifier, EntityOptimizationPlan, PlanAction
from agentgeo.projects import BudgetUsage, TaskPlan
from agentgeo.projects.accounting import remaining_limits

from .scope import EntityRunScope


class ToolStudy(ContractModel):
    plan: TaskPlan
    scope: EntityRunScope
    development_query_id: str
    asset_id: str
    target_element_ids: tuple[str, ...] = ()
    source_order: tuple[str, ...] = Field(min_length=1)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    tools: tuple[EntityEditTool, ...] = Field(min_length=1)
    replays: dict[FactModelTool, Replay] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if self.scope.measurement_mode != "sandbox" or self.scope.edit_tool != "auto":
            raise ValueError("对照仅接受显式授权多工具的独立沙箱范围")
        self.scope.validate_plan(self.plan)
        task = self.scope.task
        asset = require_editable_asset(task, self.asset_id)
        if not self.scope.relevant_fact_ids.get(self.development_query_id):
            raise ValueError("须提供已冻结开发题和关联事实")
        if self.plan.entity_scope_sha256 and self.plan.entity_scope_sha256 != sha256_text(
                self.scope.model_dump_json(round_trip=True)):
            raise ValueError("任务范围与已冻结项目不一致")
        if any(not q.relevant_fact_ids for q in self.plan.queries.hidden_validation_queries()):
            raise ValueError("每道留出题须有独立评分依据")
        tools = {"approved_fact_insertion", *self.tools}
        if len(tools) != len(self.tools) + 1 or not tools <= self.scope.edit_permissions(self.plan):
            raise ValueError("对照工具重复或超出项目与任务的共同许可")
        if set(self.replays) != tools - LOCAL_EDIT_TOOLS:
            raise ValueError("模型组必须逐项提供初次与重复执行的离线响应及完整记账字段")
        limits = self.limits()
        if limits.max_rounds < 2 or limits.max_tool_calls < 2:
            raise ValueError("各组须预留初次和重复执行额度")
        for replay in self.replays.values():
            replay.check_budget(limits)
        corpus = build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of, config=self.retrieval)
        if (tuple(d.asset_id for d in corpus.documents) != self.source_order
                or self.asset_id not in self.source_order):
            raise ValueError("来源顺序须与冻结的可见语料完全一致")
        page = BeautifulSoup(asset.active_version.content, "html.parser")
        for name in self.target_element_ids:
            nodes = page.find_all(id=name)
            if len(nodes) != 1 or nodes[0].name not in ("p", "li", "td"):
                raise ValueError("仅能事先圈定可唯一定位的事实段落、列表项或单元格")
        return self

    def limits(self):
        return remaining_limits(BudgetUsage(), self.plan.budget, self.scope.task.budget)

    def fingerprint(self):
        payload = self.model_dump(mode="json")
        task = payload["scope"]["task"]
        task["allowed_actions"] = sorted(task["allowed_actions"])
        return sha256_text(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def _single_action(task, query_id, asset_id, fact_ids, tool, replay, trial_id):
    cap = ActionBudgetCap(
        max_rounds=1, max_tool_calls=1, max_model_calls=int(bool(replay)),
        max_tokens=max(r.tokens for r in replay.replies) if replay else 0,
        max_cost_cny=max(r.cost_cny for r in replay.replies) if replay else Decimal("0"),
    )
    action = PlanAction(
        action_id=trial_id, action_type="edit_existing_asset", edit_tool=tool, gap_ids=[trial_id],
        title="核对指定事实及限定条件", query_ids=[query_id], fact_ids=fact_ids, target_asset_id=asset_id,
        expected_metrics=["fact_error_rate"], risk_level="medium", risk_notes="仅离线对照",
        budget_cap=cap, stop_conditions=["超出额度"], rationale="冻结的单工具对照",
        critical=False, business_priority=1, evidence_strength=1, affected_query_count=1,
    )
    return EntityOptimizationPlan(
        plan_id=trial_id, task_id=task.task_id, status="planned", existing_asset_edits_enabled=True,
        actions=[action], budget_limits=task.budget, budget_committed=cap,
        stop_conditions=action.stop_conditions, summary="隔离沙箱，不发布",
    )


async def _run_arm(task, limits, query_id, asset_id, fact_ids, tool, replay, trial_id):
    tracker = BudgetTracker(limits)
    agent = OptimizationAgent(_ReplayModel(replay) if replay else None, tracker)
    plan = _single_action(task, query_id, asset_id, fact_ids, tool, replay, trial_id)
    candidate = task.snapshot
    verdict = "original"
    codes = []
    stable = None
    for attempt in range(2):
        current = task.model_copy(update={"snapshot": candidate})
        execution = await agent.generate_entity(task=current, plan=plan, allowed_tools={"edit_existing_asset", tool})
        unchanged = execution.stop_reason == "no_content_change"
        if attempt:
            stable = unchanged
            if not unchanged and execution.stop_reason:
                codes.append(execution.stop_reason)
            break
        if unchanged:
            verdict = "unchanged"
        elif not execution.verification_ready:
            verdict = "blocked"
            codes.append(execution.stop_reason or "no_candidate")
            break
        else:
            checked = await EntityGroupVerifier().verify(task=task, execution=execution)
            verdict = checked.status.value
            codes = sorted({f.code for f in checked.findings})
            candidate = execution.candidate_snapshot
    usage = tracker.snapshot()
    return candidate, {
        "verification": verdict, "issues": codes, "repeat_identical": stable,
        "model_calls": usage.model_calls_used, "tool_calls": usage.tool_calls_used,
        "tokens": usage.tokens_used, "cost_cny": str(usage.cost_used_cny),
    }


async def run_study(study: ToolStudy):
    """运行阶段只提供开发题，所有版本冻结后才向评分器提供留出题。"""
    study = ToolStudy.model_validate(study.model_dump(round_trip=True))
    frozen = study.fingerprint()
    task = study.scope.task
    trials = {"original": (task.snapshot, {
        "verification": "original", "issues": [], "repeat_identical": None,
        "model_calls": 0, "tool_calls": 0, "tokens": 0, "cost_cny": "0",
    })}
    for tool in ("approved_fact_insertion", *study.tools):
        trials[tool] = await _run_arm(
            task, study.limits(), study.development_query_id, study.asset_id,
            study.scope.relevant_fact_ids[study.development_query_id], tool, study.replays.get(tool),
            "study-" + sha256_text(task.task_id + "|" + tool)[:16],
        )
    if frozen != study.fingerprint():
        raise ValueError("评分前冻结输入发生变化")
    arms = {}
    for name, (candidate, info) in trials.items():
        scores = score_arm(
            task=task, candidate=candidate, config=study.retrieval, source_order=study.source_order,
            asset_id=study.asset_id, regions=study.target_element_ids, tool=name,
            holdout=study.plan.queries.hidden_validation_queries(),
        )
        arms[name] = {**info, **scores}
    for arm in arms.values():
        arm["eligible"] = (arm["verification"] in {"pass", "unchanged", "original"}
                           and not arm["non_target_changed"] and arm["repeat_identical"] is not False)
        arm["delta_pp"] = {
            ref: round(100 * (arm["macro_holdout_accuracy"] - arms[ref]["macro_holdout_accuracy"]), 6)
            for ref in ("original", "approved_fact_insertion")
        }
        for cluster, row in arm["clusters"].items():
            row["delta_pp"] = {
                ref: round(100 * (row["holdout_accuracy"]["rate"]
                                  - arms[ref]["clusters"][cluster]["holdout_accuracy"]["rate"]), 6)
                for ref in ("original", "approved_fact_insertion")
            }
    return {
        "method": "offline-extractive-v1", "input_sha256": frozen,
        "query_version": study.plan.queries.version, "source_order": list(study.source_order),
        "limits_per_arm": study.limits().model_dump(mode="json"), "arms": arms,
    }
