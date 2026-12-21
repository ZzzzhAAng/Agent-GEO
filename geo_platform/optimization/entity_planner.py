"""T05 实体优化规划：合并差距、选择许可行动并分配预算。"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Mapping, Sequence

from geo_platform.core import Fact, sha256_text
from geo_platform.knowledge import (
    AssetControl,
    EntityAction,
    EntityOptimizationTask,
)
from geo_platform.measurement import (
    DiagnosisResult,
    DiagnosisStatus,
    EntityGap,
    GapCategory,
    GapEvidenceKind,
)

from .entity_plan import (
    ActionBudgetCap,
    DeferredGap,
    DeferralReason,
    EntityOptimizationPlan,
    EntityPlanStatus,
    PlanAction,
    PlanActionType,
    PlanMeasurementFailure,
    PlanRisk,
)


DEFAULT_ACTION_BUDGETS: dict[PlanActionType, ActionBudgetCap] = {
    PlanActionType.COLLECT_EVIDENCE: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=0,
        max_model_calls=1,
        max_tokens=1_500,
        max_cost_cny=None,
    ),
    PlanActionType.EDIT_EXISTING_ASSET: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_tokens=12_000,
        max_cost_cny=None,
    ),
    PlanActionType.CREATE_ASSET: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_tokens=7_000,
        max_cost_cny=None,
    ),
    PlanActionType.EXTERNAL_CORRECTION: ActionBudgetCap(
        max_rounds=1,
        max_tool_calls=1,
        max_model_calls=1,
        max_tokens=2_000,
        max_cost_cny=None,
    ),
    PlanActionType.OBSERVE: ActionBudgetCap(
        max_rounds=0,
        max_tool_calls=0,
        max_model_calls=0,
        max_tokens=0,
        max_cost_cny=Decimal("0"),
    ),
}


_MUTATING_ACTIONS = {
    PlanActionType.EDIT_EXISTING_ASSET,
    PlanActionType.CREATE_ASSET,
    PlanActionType.EXTERNAL_CORRECTION,
}


class EntityOptimizationPlanner:
    def __init__(
        self,
        *,
        action_budgets: Mapping[PlanActionType, ActionBudgetCap] | None = None,
    ):
        self._budgets = dict(DEFAULT_ACTION_BUDGETS)
        if action_budgets is not None:
            unknown = set(action_budgets) - set(self._budgets)
            if unknown:
                raise ValueError(f"未知行动预算类型：{unknown}")
            self._budgets.update(action_budgets)

    def plan(
        self,
        *,
        task: EntityOptimizationTask,
        diagnoses: Sequence[DiagnosisResult],
        query_priorities: Mapping[str, float] | None = None,
        allow_existing_asset_edits: bool = True,
    ) -> EntityOptimizationPlan:
        if not diagnoses:
            raise ValueError("实体规划至少需要一份诊断结果")
        query_priorities = query_priorities or {}
        task_query_ids = {
            query.query_id
            for cluster in task.intent_clusters
            for query in cluster.queries
        }
        for query_id, priority in query_priorities.items():
            if query_id not in task_query_ids:
                raise ValueError(f"业务优先级包含计划外问题：{query_id}")
            if not math.isfinite(float(priority)) or priority < 0:
                raise ValueError("业务优先级必须为非负有限数值")
        eligible_facts = {
            fact.fact_id: fact for fact in task.facts_for_generation()
        }
        deduped_gaps: dict[str, EntityGap] = {}
        failures: dict[tuple[str, str], PlanMeasurementFailure] = {}
        for diagnosis in diagnoses:
            if diagnosis.query_id not in task_query_ids:
                raise ValueError(
                    f"诊断问题不在任务意图簇中：{diagnosis.query_id}"
                )
            if diagnosis.status == DiagnosisStatus.MEASUREMENT_FAILED:
                failures[(diagnosis.answer_id, diagnosis.query_id)] = (
                    PlanMeasurementFailure(
                        answer_id=diagnosis.answer_id,
                        query_id=diagnosis.query_id,
                        error=diagnosis.measurement_error or "measurement_failed",
                    )
                )
                continue
            for gap in diagnosis.gaps:
                if gap.answer_id != diagnosis.answer_id or gap.query_id != diagnosis.query_id:
                    raise ValueError("差距与诊断答案/问题不一致")
                unknown_facts = set(gap.fact_ids) - set(eligible_facts)
                if unknown_facts:
                    raise ValueError(
                        "规划引用了非当前批准公开事实："
                        + ", ".join(sorted(unknown_facts))
                    )
                deduped_gaps[gap.gap_id] = gap

        deferred_by_id: dict[str, DeferredGap] = {}
        grouped: dict[tuple, dict] = {}

        def defer(gap: EntityGap, reason: DeferralReason, note: str) -> None:
            deferred_by_id[gap.gap_id] = DeferredGap(
                gap_id=gap.gap_id,
                query_id=gap.query_id,
                fact_ids=gap.fact_ids,
                reason=reason,
                note=note,
            )

        for gap in deduped_gaps.values():
            missing_evidence = (
                gap.category == GapCategory.UNKNOWN
                and bool(gap.fact_ids)
                and not gap.claim_ids
                and not any(
                    item.kind
                    in {
                        GapEvidenceKind.ASSET_CHUNK,
                        GapEvidenceKind.RETRIEVED_SNIPPET,
                    }
                    for item in gap.evidence
                )
            )
            if missing_evidence:
                if EntityAction.COLLECT_EVIDENCE not in task.allowed_actions:
                    defer(
                        gap,
                        DeferralReason.ACTION_NOT_ALLOWED,
                        "缺少公开证据，但任务未允许补充证据。",
                    )
                    continue
                chosen_type = PlanActionType.COLLECT_EVIDENCE
                target_asset_id = None
                target_location = None
            else:
                if gap.requires_human_review or not gap.actionable:
                    reason = (
                        DeferralReason.REQUIRES_REVIEW
                        if gap.requires_human_review
                        else DeferralReason.NON_ACTIONABLE
                    )
                    defer(gap, reason, "该差距在当前证据下不能直接转为行动。")
                    continue
                if not gap.fact_ids:
                    defer(
                        gap,
                        DeferralReason.NON_ACTIONABLE,
                        "差距未关联可定位的批准事实。",
                    )
                    continue
                fact = eligible_facts.get(gap.fact_ids[0])
                if fact is None:
                    defer(
                        gap,
                        DeferralReason.NON_ACTIONABLE,
                        "关联事实不在当前有效事实集中。",
                    )
                    continue
                target_asset_id = self._target_asset_id(task, gap, fact)
                asset = (
                    task.snapshot.asset(target_asset_id)
                    if target_asset_id is not None
                    else None
                )
                choice = self._action_choice(
                    task, gap, asset, allow_existing_asset_edits
                )
                if choice is None:
                    reason, note = self._no_action_reason(task, gap, asset)
                    defer(gap, reason, note)
                    continue
                chosen_type = choice
                if chosen_type == PlanActionType.CREATE_ASSET:
                    target_asset_id = None
                    target_location = (
                        f"independent_faq:{fact.entity_id}:{fact.attribute}"
                    )
                else:
                    target_location = None
            key = (
                chosen_type,
                target_asset_id,
                target_location,
                tuple(gap.fact_ids),
            )
            draft = grouped.setdefault(
                key,
                {
                    "action_type": chosen_type,
                    "target_asset_id": target_asset_id,
                    "target_location": target_location,
                    "fact_ids": gap.fact_ids,
                    "gaps": [],
                },
            )
            draft["gaps"].append(gap)

        ranked = sorted(
            grouped.values(),
            key=lambda item: self._group_sort_key(
                item, query_priorities, task
            ),
        )
        used_rounds = used_tools = used_calls = used_tokens = 0
        used_cost = Decimal("0")
        all_costs_known = True
        accepted: list[dict] = []
        for item in ranked:
            estimate = self._budgets[item["action_type"]]
            gaps = item["gaps"]
            if (
                task.budget.max_cost_cny is not None
                and estimate.max_cost_cny is None
            ):
                for gap in gaps:
                    defer(
                        gap,
                        DeferralReason.COST_UNAVAILABLE,
                        "任务设置了金额上限，但该行动没有可用费用估算。",
                    )
                continue
            if (
                used_rounds + estimate.max_rounds > task.budget.max_rounds
                or used_tools + estimate.max_tool_calls > task.budget.max_tool_calls
                or used_calls + estimate.max_model_calls
                > task.budget.max_model_calls
                or used_tokens + estimate.max_tokens > task.budget.max_tokens
                or (
                    task.budget.max_cost_cny is not None
                    and used_cost + (estimate.max_cost_cny or Decimal("0"))
                    > task.budget.max_cost_cny
                )
            ):
                for gap in gaps:
                    defer(
                        gap,
                        DeferralReason.INSUFFICIENT_BUDGET,
                        "剩余预算不足，保留差距但不派发该行动。",
                    )
                continue
            used_rounds += estimate.max_rounds
            used_tools += estimate.max_tool_calls
            used_calls += estimate.max_model_calls
            used_tokens += estimate.max_tokens
            if estimate.max_cost_cny is None:
                all_costs_known = False
            else:
                used_cost += estimate.max_cost_cny
            accepted.append({**item, "estimate": estimate})

        last_mutating: dict[str, str] = {}
        actions: list[PlanAction] = []
        for item in accepted:
            gaps: list[EntityGap] = item["gaps"]
            gap_ids = tuple(sorted(gap.gap_id for gap in gaps))
            query_ids = tuple(sorted({gap.query_id for gap in gaps}))
            fact_ids = tuple(sorted({fid for gap in gaps for fid in gap.fact_ids}))
            action_type: PlanActionType = item["action_type"]
            target_asset_id = item["target_asset_id"]
            target_location = item["target_location"]
            categories = sorted({gap.category.value for gap in gaps})
            action_id = "action-" + sha256_text(
                "|".join(
                    [
                        task.task_id,
                        action_type.value,
                        target_asset_id or "",
                        target_location or "",
                        *fact_ids,
                        *gap_ids,
                    ]
                )
            )[:16]
            dependencies: tuple[str, ...] = ()
            target_key = target_asset_id or target_location
            if action_type in _MUTATING_ACTIONS and target_key:
                previous = last_mutating.get(target_key)
                if previous is not None:
                    dependencies = (previous,)
                last_mutating[target_key] = action_id
            primary_gap = max(
                gaps,
                key=lambda gap: (
                    self._critical_rank(gap),
                    gap.confidence,
                ),
            )
            fact = eligible_facts.get(fact_ids[0]) if fact_ids else None
            asset = (
                task.snapshot.asset(target_asset_id)
                if target_asset_id is not None
                else None
            )
            title = self._title(action_type, primary_gap, fact, asset)
            risk_level, risk_notes = self._risk(action_type, primary_gap)
            expected_metrics = self._expected_metrics(action_type, primary_gap)
            preconditions = self._preconditions(action_type)
            stop_conditions = self._stop_conditions(action_type)
            rationale = (
                f"合并 {len(gaps)} 个差距，覆盖 {len(query_ids)} 个问题，"
                f"类别为 {', '.join(categories)}。"
                + self._action_reason(action_type, primary_gap)
            )
            business_priority = max(
                float(query_priorities.get(query_id, 1.0))
                for query_id in query_ids
            )
            actions.append(
                PlanAction(
                    action_id=action_id,
                    action_type=action_type,
                    title=title,
                    gap_ids=gap_ids,
                    query_ids=query_ids,
                    fact_ids=fact_ids,
                    target_asset_id=target_asset_id,
                    target_location=target_location,
                    depends_on_action_ids=dependencies,
                    expected_metrics=expected_metrics,
                    risk_level=risk_level,
                    risk_notes=risk_notes,
                    budget_cap=item["estimate"],
                    stop_conditions=stop_conditions,
                    preconditions=preconditions,
                    rationale=rationale,
                    critical=any(self._is_critical(gap) for gap in gaps),
                    business_priority=business_priority,
                    evidence_strength=max(gap.confidence for gap in gaps),
                    affected_query_count=len(query_ids),
                )
            )

        deferred = sorted(
            deferred_by_id.values(),
            key=lambda item: (item.reason.value, item.gap_id),
        )
        failure_list = tuple(
            sorted(failures.values(), key=lambda item: (item.query_id, item.answer_id))
        )
        if actions:
            status = EntityPlanStatus.PLANNED
        elif failure_list and not deferred:
            status = EntityPlanStatus.MEASUREMENT_FAILED
        elif deferred:
            blocking = any(
                item.reason
                not in {
                    DeferralReason.REQUIRES_REVIEW,
                    DeferralReason.NON_ACTIONABLE,
                }
                for item in deferred
            )
            status = (
                EntityPlanStatus.BLOCKED
                if blocking
                else EntityPlanStatus.NEEDS_REVIEW
            )
        elif failure_list:
            status = EntityPlanStatus.MEASUREMENT_FAILED
        else:
            status = EntityPlanStatus.NO_CHANGE
        committed_cost = used_cost if all_costs_known else None
        committed = ActionBudgetCap(
            max_rounds=used_rounds,
            max_tool_calls=used_tools,
            max_model_calls=used_calls,
            max_tokens=used_tokens,
            max_cost_cny=committed_cost,
        )
        summary = self._summary(status, actions, deferred, failure_list)
        plan_id_payload = "|".join(
            [
                task.task_id,
                status.value,
                str(allow_existing_asset_edits),
                *(
                    f"{action.action_id}:{action.budget_cap.model_dump_json()}"
                    for action in actions
                ),
                *(
                    f"{gap.gap_id}:{gap.reason.value}"
                    for gap in deferred
                ),
                *(failure.answer_id for failure in failure_list),
            ]
        )
        return EntityOptimizationPlan(
            plan_id="plan-" + sha256_text(plan_id_payload)[:16],
            task_id=task.task_id,
            status=status,
            existing_asset_edits_enabled=allow_existing_asset_edits,
            actions=tuple(actions),
            deferred_gaps=tuple(deferred),
            measurement_failures=failure_list,
            budget_limits=task.budget,
            budget_committed=committed,
            stop_conditions=(
                "独立事实核验未通过、来源权限不足或企业审核未通过时不发布。",
                "总预算耗尽、每实体轮次用尽或连续两轮无改善时停止派发。",
                "任何行动不得改写批准事实；只允许基于批准事实修正公开表达。",
            ),
            summary=summary,
        )

    @staticmethod
    def _critical_rank(gap: EntityGap) -> int:
        return 1 if EntityOptimizationPlanner._is_critical(gap) else 0

    @staticmethod
    def _is_critical(gap: EntityGap) -> bool:
        return gap.category in {
            GapCategory.FACT_ERROR,
            GapCategory.SOURCE_CONFLICT,
        }

    @staticmethod
    def _target_asset_id(
        task: EntityOptimizationTask, gap: EntityGap, fact: Fact
    ) -> str | None:
        chunk_assets = [
            item.asset_id
            for item in gap.evidence
            if item.kind
            in {
                GapEvidenceKind.ASSET_CHUNK,
                GapEvidenceKind.RETRIEVED_SNIPPET,
            }
            and item.asset_id is not None
        ]
        fact_asset = None
        for record in task.snapshot.current_fact_records():
            if record.fact.fact_id == fact.fact_id:
                if record.evidence.asset_id is not None:
                    fact_asset = record.evidence.asset_id
                break
        if gap.category == GapCategory.SOURCE_CONFLICT:
            return chunk_assets[0] if chunk_assets else fact_asset
        if gap.category == GapCategory.FACT_ERROR:
            return fact_asset
        return chunk_assets[0] if chunk_assets else fact_asset

    @staticmethod
    def _action_choice(
        task: EntityOptimizationTask,
        gap: EntityGap,
        asset,
        allow_existing_asset_edits: bool = True,
    ) -> PlanActionType | None:
        allowed = task.allowed_actions
        can_edit = (
            asset is not None
            and asset.editable
            and asset.asset_id in task.authorized_asset_ids
            and EntityAction.EDIT_EXISTING_ASSET in allowed
            and allow_existing_asset_edits
        )
        if gap.category == GapCategory.SOURCE_CONFLICT:
            if can_edit:
                return PlanActionType.EDIT_EXISTING_ASSET
            if (
                asset is not None
                and asset.control == AssetControl.EXTERNAL_READ_ONLY
                and EntityAction.EXTERNAL_CORRECTION in allowed
            ):
                return PlanActionType.EXTERNAL_CORRECTION
            if EntityAction.OBSERVE in allowed:
                return PlanActionType.OBSERVE
            return None
        if gap.category == GapCategory.FACT_ERROR:
            if can_edit:
                return PlanActionType.EDIT_EXISTING_ASSET
            if EntityAction.OBSERVE in allowed:
                return PlanActionType.OBSERVE
            return None
        if gap.category in {
            GapCategory.RETRIEVAL_OMISSION,
            GapCategory.CONTEXT_TRUNCATION,
            GapCategory.FACT_OMISSION,
        }:
            if can_edit:
                return PlanActionType.EDIT_EXISTING_ASSET
            if EntityAction.CREATE_ASSET in allowed:
                return PlanActionType.CREATE_ASSET
            if EntityAction.OBSERVE in allowed:
                return PlanActionType.OBSERVE
            return None
        if EntityAction.OBSERVE in allowed:
            return PlanActionType.OBSERVE
        return None

    @staticmethod
    def _no_action_reason(
        task: EntityOptimizationTask, gap: EntityGap, asset
    ) -> tuple[DeferralReason, str]:
        if asset is not None and not asset.editable:
            return (
                DeferralReason.NO_EDIT_PERMISSION,
                "目标资产只读或为第三方来源，且没有允许的替代行动。",
            )
        if asset is not None and asset.asset_id not in task.authorized_asset_ids:
            return (
                DeferralReason.NO_EDIT_PERMISSION,
                "目标资产未列入任务的显式修改授权。",
            )
        return (
            DeferralReason.ACTION_NOT_ALLOWED,
            "任务的允许动作中没有可处理该差距的类型。",
        )

    def _group_sort_key(
        self,
        item: dict,
        query_priorities: Mapping[str, float],
        task: EntityOptimizationTask,
    ) -> tuple:
        gaps = item["gaps"]
        critical = any(self._is_critical(gap) for gap in gaps)
        business_priority = max(
            float(query_priorities.get(gap.query_id, 1.0))
            for gap in gaps
        )
        evidence_strength = max(gap.confidence for gap in gaps)
        affected_queries = len({gap.query_id for gap in gaps})
        estimate = self._budgets[item["action_type"]]
        if estimate.max_cost_cny is not None:
            cost_key: tuple[int, Decimal, int] = (
                0,
                estimate.max_cost_cny,
                estimate.max_tokens,
            )
        else:
            cost_key = (
                1,
                Decimal(estimate.max_tokens),
                estimate.max_model_calls * 1000,
            )
        return (
            0 if critical else 1,
            -business_priority,
            -evidence_strength,
            -affected_queries,
            cost_key,
            item["action_type"].value,
            item["target_asset_id"] or "",
            item["target_location"] or "",
            item["fact_ids"],
        )

    @staticmethod
    def _title(
        action_type: PlanActionType,
        gap: EntityGap,
        fact: Fact | None,
        asset,
    ) -> str:
        attribute = fact.attribute if fact is not None else "相关事实"
        asset_title = asset.title if asset is not None else "目标资产"
        if action_type == PlanActionType.EDIT_EXISTING_ASSET:
            return f"修正或明确《{asset_title}》中的事实表达：{attribute}"
        if action_type == PlanActionType.CREATE_ASSET:
            return f"新建独立 FAQ 说明：{attribute}"
        if action_type == PlanActionType.EXTERNAL_CORRECTION:
            return f"发起第三方纠错工单：《{asset_title}》"
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return f"补充并核验事实证据：{attribute}"
        return f"保持观察，等待权限或来源状态变化：{attribute}"

    @staticmethod
    def _risk(
        action_type: PlanActionType, gap: EntityGap
    ) -> tuple[PlanRisk, str]:
        if action_type == PlanActionType.OBSERVE:
            return PlanRisk.LOW, "不改稿，仅等待权限或来源状态变化并保留证据。"
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return PlanRisk.LOW, "只发起证据核对，不直接改变回答模型见到的公开语料。"
        if action_type == PlanActionType.EXTERNAL_CORRECTION:
            return PlanRisk.MEDIUM, "涉及外部来源和沟通工单，不自动改动第三方内容。"
        if action_type == PlanActionType.CREATE_ASSET:
            return PlanRisk.MEDIUM, "新建内容若未核验可能扩大公开主张或与旧页面重复。"
        if gap.category == GapCategory.SOURCE_CONFLICT:
            return PlanRisk.HIGH, "来源之间已经矛盾，直接修改可能固化错误版本或遗漏限定条件。"
        return PlanRisk.MEDIUM, "现有资产修改可能改变事实表述、版本限定或引用支持。"

    @staticmethod
    def _expected_metrics(
        action_type: PlanActionType, gap: EntityGap
    ) -> tuple[str, ...]:
        if action_type == PlanActionType.OBSERVE:
            return ("no_regression", "review_status")
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return ("evidence_completeness", "diagnostic_coverage")
        if gap.category in {
            GapCategory.FACT_ERROR,
            GapCategory.SOURCE_CONFLICT,
        }:
            return (
                "verifiable_assertion_error_rate",
                "required_fact_coverage",
            )
        return (
            "visible_evidence_coverage",
            "target_mention_or_citation_rate",
        )

    @staticmethod
    def _preconditions(action_type: PlanActionType) -> tuple[str, ...]:
        base = ("仅使用任务基准日已批准且公开的事实。",)
        if action_type in {
            PlanActionType.EDIT_EXISTING_ASSET,
            PlanActionType.CREATE_ASSET,
        }:
            return (
                *base,
                "候选改动必须通过独立事实核验和企业审核，未通过不得进入公开语料。",
            )
        if action_type == PlanActionType.EXTERNAL_CORRECTION:
            return (
                *base,
                "保留来源版本和差异，不自动修改不可编辑的第三方内容。",
            )
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return (
                *base,
                "补证项必须关联事实和差距，未批准材料不得写入回答或资产。",
            )
        return (
            *base,
            "权限或来源状态变化前不修改资产。",
        )

    @staticmethod
    def _stop_conditions(action_type: PlanActionType) -> tuple[str, ...]:
        if action_type == PlanActionType.OBSERVE:
            return (
                "权限、来源版本或任务目标发生变化时重新诊断，否则保持现状。",
            )
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return (
                "证据仍未获批准或不足以支持事实时停止，不进入修改阶段。",
            )
        return (
            "独立核验不通过、预算耗尽或复测无改善时停止并保留最近合格版本。",
        )

    @staticmethod
    def _action_reason(
        action_type: PlanActionType, gap: EntityGap
    ) -> str:
        if action_type == PlanActionType.OBSERVE:
            return "当前没有授权修改路径，选择观察以避免越权。"
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return "现有语料不足以证明事实，需要先补证。"
        if action_type == PlanActionType.EXTERNAL_CORRECTION:
            return "矛盾来源不可由企业直接编辑，先发起纠错工单。"
        if action_type == PlanActionType.CREATE_ASSET:
            return "已有证据可用但没有可修改的授权页面，生成独立草稿作为候选。"
        return "在授权的已有资产上形成受控修改候选，交由核验和复测决定是否保留。"

    @staticmethod
    def _summary(
        status: EntityPlanStatus,
        actions: Sequence[PlanAction],
        deferred: Sequence[DeferredGap],
        failures: Sequence[PlanMeasurementFailure],
    ) -> str:
        if status == EntityPlanStatus.PLANNED:
            return (
                f"规划 {len(actions)} 项行动，处理 "
                f"{sum(len(action.gap_ids) for action in actions)} 个差距；"
                f"{len(deferred)} 个差距延期，{len(failures)} 条测量失败。"
            )
        if status == EntityPlanStatus.NO_CHANGE:
            return "未发现需要行动的实体信息差距。"
        if status == EntityPlanStatus.NEEDS_REVIEW:
            return (
                f"{len(deferred)} 个差距需要人工复核或额外确认，当前不安排改稿。"
            )
        if status == EntityPlanStatus.BLOCKED:
            return (
                f"{len(deferred)} 个差距因权限、动作许可或预算不足未进入计划。"
            )
        return f"测量失败，未产生改稿计划；失败记录 {len(failures)} 条。"
