"""合并差距、选择获准资产并编排行动依赖。"""
from __future__ import annotations

from typing import Mapping, Sequence

from agentgeo.core import Fact, sha256_text
from agentgeo.knowledge import AssetControl, EntityAction, EntityOptimizationTask, model_task_view
from agentgeo.measurement import (
    DiagnosisResult,
    DiagnosisStatus,
    EntityGap,
    GapCategory,
    GapEvidenceKind,
)
from agentgeo.measurement.evidence.public_links import public_source
from agentgeo.measurement.metrics.policy import is_entity_metric
from agentgeo.optimization.planning.contracts import (
    ActionBudgetCap,
    DeferralReason,
    DeferredGap,
    EntityOptimizationPlan,
    EntityPlanStatus,
    PlanAction,
    PlanActionType,
    PlanMeasurementFailure,
)

from .budget import DEFAULT_ACTION_BUDGETS, allocate_budget, defer
from .prioritization import action_risk, is_critical, rank_groups
from .tool_selection import edit_estimate, linking_target, locate_truncation, select_edit_tool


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
        entity_metrics: tuple[str, ...] = (),
        group_edits_by_asset: bool = False,
        edit_tool: str | None = None,
        allowed_edit_tools: frozenset[str] | None = None,
    ):
        if any(not is_entity_metric(name) for name in entity_metrics):
            raise ValueError("行动效果必须使用实体指标")
        self._entity_metrics = entity_metrics
        self._group_edits_by_asset = group_edits_by_asset
        self._edit_tool = edit_tool
        self._grants = frozenset({edit_tool}) if allowed_edit_tools is None else allowed_edit_tools
        self._budgets = dict(DEFAULT_ACTION_BUDGETS)
        if action_budgets is not None:
            unknown = set(action_budgets) - set(self._budgets)
            if unknown:
                raise ValueError(f"未知行动预算类型：{unknown}")
            self._budgets.update(action_budgets)

    def _groups(self, task, diagnoses, allow_existing_asset_edits):
        if not diagnoses:
            raise ValueError("实体规划至少需要一份诊断结果")
        task_query_ids = {
            query.query_id
            for cluster in task.intent_clusters
            for query in cluster.queries
        }
        eligible_facts = {
            fact.fact_id: fact for fact in task.facts_for_generation()
        }
        deduped_gaps: dict[str, EntityGap] = {}
        modes = {d.measurement_mode for d in diagnoses}
        if len(modes) != 1:
            raise ValueError("不能混合自然观测与沙箱诊断")
        mode, = modes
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

        for gap in deduped_gaps.values():
            link_target = None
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
                        deferred_by_id, gap,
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
                    defer(deferred_by_id, gap, reason, "该差距在当前证据下不能直接转为行动。")
                    continue
                if not gap.fact_ids:
                    defer(
                        deferred_by_id, gap,
                        DeferralReason.NON_ACTIONABLE,
                        "差距未关联可定位的批准事实。",
                    )
                    continue
                fact = eligible_facts.get(gap.fact_ids[0])
                if fact is None:
                    defer(
                        deferred_by_id, gap,
                        DeferralReason.NON_ACTIONABLE,
                        "关联事实不在当前有效事实集中。",
                    )
                    continue
                facts = [eligible_facts[key] for key in gap.fact_ids]
                link_target = linking_target(task, gap, facts, self._edit_tool, self._grants)
                target_asset_id = link_target or self._target_asset_id(task, gap, fact)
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
                    defer(deferred_by_id, gap, reason, note)
                    continue
                chosen_type = choice
                if chosen_type == PlanActionType.CREATE_ASSET:
                    target_asset_id = None
                    target_location = (
                        f"independent_faq:{fact.entity_id}:{fact.attribute}"
                    )
                else:
                    target_location = None
            tool = None
            if chosen_type == PlanActionType.EDIT_EXISTING_ASSET:
                policy = "evidence_linking" if link_target else self._edit_tool
                tool = select_edit_tool(task, gap, asset, facts, mode, policy, self._grants)
                if self._edit_tool is not None and tool is None:
                    defer(deferred_by_id, gap, DeferralReason.ACTION_NOT_ALLOWED,
                          "当前缺口没有获准的适用编辑工具，保留原文待复核。")
                    continue
                if tool == "evidence_linking" and any(not public_source(task, f, target_asset_id) for f in facts):
                    if EntityAction.COLLECT_EVIDENCE not in task.allowed_actions:
                        defer(deferred_by_id, gap, DeferralReason.ACTION_NOT_ALLOWED,
                              "无有效公开证据链接且未授权补证。")
                        continue
                    chosen_type, tool = PlanActionType.COLLECT_EVIDENCE, None
                    target_asset_id = None
            excerpt = None
            if tool == "bluf_optimization" and gap.category == GapCategory.CONTEXT_TRUNCATION:
                try:
                    excerpt = locate_truncation(task, gap, asset, facts, mode)
                except ValueError as exc:
                    defer(deferred_by_id, gap, DeferralReason.REQUIRES_REVIEW, str(exc))
                    continue
            # 只有同一工具和资产下的行动才能合并。
            merge = excerpt is not None or tool == "fact_table" or (
                self._group_edits_by_asset and tool is None and chosen_type == PlanActionType.EDIT_EXISTING_ASSET
            )
            key = (
                chosen_type, tool, excerpt is not None,
                target_asset_id,
                target_location,
                () if merge else tuple(gap.fact_ids),
            )
            draft = grouped.setdefault(
                key,
                {
                    "action_type": chosen_type, "edit_tool": tool,
                    "estimate": edit_estimate(self._budgets[chosen_type], tool, extractive=excerpt is not None),
                    "excerpts": {},
                    "target_asset_id": target_asset_id,
                    "target_location": target_location,
                    "fact_ids": gap.fact_ids,
                    "gaps": [],
                },
            )
            draft["gaps"].append(gap)
            if excerpt is not None:
                draft["excerpts"].setdefault(excerpt.fact_id, excerpt)
            if merge:
                draft["fact_ids"] = tuple(sorted(set(draft["fact_ids"]).union(gap.fact_ids)))

        for item in grouped.values():
            item["action_id"] = "action-" + sha256_text("|".join([
                task.task_id, item["action_type"].value, item["target_asset_id"] or "",
                *([item["edit_tool"]] if item["edit_tool"] else []),
                *(e.model_dump_json() for e in item["excerpts"].values()),
                item["target_location"] or "", *sorted(item["fact_ids"]),
                *sorted(gap.gap_id for gap in item["gaps"]),
            ]))[:16]
        return tuple(grouped.values()), deferred_by_id, failures

    def options(self, *, task, diagnoses, model_id=None):
        """模型只接收经规则筛选与合并的行动摘要，没有权限或预算写入口。"""
        groups, _, _ = self._groups(task, diagnoses, True)
        view = model_task_view(task, model_id=model_id)
        assets = {a.asset_id for a in view.snapshot.assets}
        facts = {f.fact_id for f in view.facts_for_generation()}
        if any((g["target_asset_id"] and g["target_asset_id"] not in assets)
               or not set(g["fact_ids"]) <= facts
               or any(e.asset_id and e.asset_id not in assets for gap in g["gaps"] for e in gap.evidence)
               for g in groups):
            return {}  # 受限时保留程序排序，不暴露差距原文。
        return {
            group["action_id"]: {
                "action": group["action_type"].value, "asset": group["target_asset_id"],
                "evidence": [gap.observation for gap in group["gaps"]],
                "edit_tool": group["edit_tool"],
                "estimate": group["estimate"].model_dump(mode="json"),
            }
            for group in groups
        }

    def plan(
        self,
        *,
        task: EntityOptimizationTask,
        diagnoses: Sequence[DiagnosisResult],
        query_priorities: Mapping[str, float] | None = None,
        allow_existing_asset_edits: bool = True,
        action_order: Sequence[str] | None = None,
    ) -> EntityOptimizationPlan:
        query_priorities = query_priorities or {}
        eligible_facts = {f.fact_id: f for f in task.facts_for_generation()}
        groups, deferred_by_id, failures = self._groups(task, diagnoses, allow_existing_asset_edits)
        ranked = rank_groups(task, groups, self._budgets, query_priorities, action_order)
        accepted, committed, deferred_for_budget = allocate_budget(ranked, self._budgets, task.budget)
        deferred_by_id.update(deferred_for_budget)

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
            action_id = item["action_id"]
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
                    is_critical(gap),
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
            risk_level, risk_notes = action_risk(action_type, primary_gap)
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
                    action_type=action_type, edit_tool=item["edit_tool"],
                    excerpts=tuple(item["excerpts"].values()),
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
                    critical=any(is_critical(gap) for gap in gaps),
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
        summary = self._summary(status, actions, deferred, failure_list)
        plan_id_payload = "|".join(
            [
                task.task_id,
                status.value,
                str(allow_existing_asset_edits),
                *self._entity_metrics,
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
        # 冲突仅处理定位到的来源，同等证据优先获授权的自有网页。
        if gap.category in {GapCategory.SOURCE_CONFLICT, GapCategory.CONTEXT_TRUNCATION}:
            candidates = chunk_assets
        elif gap.category == GapCategory.FACT_ERROR:
            candidates = [fact_asset] if fact_asset else list(task.authorized_asset_ids)
        else:
            candidates = [*chunk_assets, fact_asset]
        assets = [
            task.snapshot.asset(key) for key in candidates
            if key and task.snapshot.asset(key).public_readable
            and fact.entity_id in task.snapshot.asset(key).subject_entity_ids
        ]
        if not assets:
            return None
        return min(assets, key=lambda asset: (
            asset.asset_id not in task.authorized_asset_ids,
            asset.kind != "webpage",
            asset.asset_id,
        )).asset_id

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
            and asset.public_readable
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
                and asset.public_readable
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
            if EntityAction.CREATE_ASSET in allowed:
                return PlanActionType.CREATE_ASSET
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

    def _expected_metrics(
        self, action_type: PlanActionType, gap: EntityGap
    ) -> tuple[str, ...]:
        if action_type == PlanActionType.OBSERVE:
            return ("no_regression", "review_status")
        if action_type == PlanActionType.COLLECT_EVIDENCE:
            return ("evidence_completeness", "diagnostic_coverage")
        if self._entity_metrics:
            return self._entity_metrics
        if gap.category in {
            GapCategory.FACT_ERROR,
            GapCategory.SOURCE_CONFLICT,
        }:
            return ("fact_error_rate", "required_fact_coverage")
        return ("target_mention",)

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
