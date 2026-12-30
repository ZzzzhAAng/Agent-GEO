"""复核授权、事实与预算，串行派发行动并汇总隔离候选。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Mapping, Sequence

from agentgeo.core import Fact, sha256_text
from agentgeo.core.protocols import LOCAL_EDIT_TOOLS
from agentgeo.knowledge import (
    AssetControl,
    AssetModificationDenied,
    EntityAction,
    EntityOptimizationTask,
    InformationAsset,
    KnowledgeSnapshot,
    require_editable_asset,
)
from agentgeo.llm import BudgetTracker
from agentgeo.optimization.execution.contracts import (
    ActionExecution,
    ActionExecutionStatus,
    AppliedPatch,
    CorrectionTicket,
    EntityExecutionResult,
    EvidenceRequest,
    ExecutionBatchStatus,
    PatchGenerationError,
    PatchGenerator,
    PatchProposal,
    ResourceUsage,
)
from agentgeo.optimization.planning.contracts import (
    ActionBudgetCap,
    EntityOptimizationPlan,
    PlanAction,
    PlanActionType,
)

from .correction import correction_ticket
from .create_asset import create_asset, propose_faq
from .edit_asset import (ApprovedFactInsertionGenerator, ExcerptGenerator, apply_edit, generate_edit, generator_tool,
                         is_local_generator, local_generator)
from .evidence_request import evidence_request


def _usage_within_cap(usage: ResourceUsage, cap: ActionBudgetCap) -> bool:
    if (
        usage.rounds_used > cap.max_rounds
        or usage.tool_calls_used > cap.max_tool_calls
        or usage.model_calls_used > cap.max_model_calls
        or usage.tokens_used > cap.max_tokens
    ):
        return False
    if cap.max_cost_cny is not None and usage.cost_used_cny > cap.max_cost_cny:
        return False
    return True


_SUCCESS = {
    ActionExecutionStatus.CANDIDATE_CREATED,
    ActionExecutionStatus.ARTIFACT_CREATED,
    ActionExecutionStatus.OBSERVED,
}


def _record(action, status, summary, *, usage=None, **fields):
    return ActionExecution(
        action_id=action.action_id, action_type=action.action_type, status=status, edit_tool=action.edit_tool,
        excerpts=action.excerpts,
        gap_ids=action.gap_ids, fact_ids=action.fact_ids, target_asset_id=action.target_asset_id,
        target_location=action.target_location, budget_cap=action.budget_cap,
        resource_usage=usage or ResourceUsage(), summary=summary, **fields,
    )


def _failure(action, reason, error, usage=None):
    return _record(action, ActionExecutionStatus.FAILED, f"行动失败：{error}",
                   reason=reason, error=error, usage=usage)


def _skip(action, reason, summary, usage=None):
    return _record(action, ActionExecutionStatus.SKIPPED, summary, reason=reason, usage=usage)


@dataclass
class _Batch:
    """一次执行的私有工作版本。失败的行动不能写入补丁或覆盖当前版本。"""
    task: EntityOptimizationTask
    plan_id: str
    timestamp: datetime
    allow_edits: bool
    assets: dict[str, InformationAsset] = field(init=False)
    eligible: dict[str, Fact] = field(init=False)
    patches: list[AppliedPatch] = field(default_factory=list)
    requests: list[EvidenceRequest] = field(default_factory=list)
    tickets: list[CorrectionTicket] = field(default_factory=list)

    def __post_init__(self):
        self.assets = {a.asset_id: a for a in self.task.snapshot.assets}
        self.eligible = {f.fact_id: f for f in self.task.facts_for_generation()}

    def resolve_facts(self, action):
        if not set(action.fact_ids) <= self.eligible.keys():
            return ()
        facts = tuple(self.eligible[key] for key in action.fact_ids)
        if action.target_asset_id:
            asset = self.assets.get(action.target_asset_id)
            if not asset or any(f.entity_id not in asset.subject_entity_ids for f in facts):
                return ()
        return facts

    def accept(self, action, proposal, asset, *, base_version_id=None):
        version = asset.active_version
        patch = AppliedPatch(
            patch_id="patch-" + sha256_text(f"{action.action_id}|{version.version_id}")[:16],
            action_id=action.action_id, change_kind="edited" if base_version_id else "created",
            asset_id=asset.asset_id, base_version_id=base_version_id, new_version_id=version.version_id,
            new_content_sha256=version.content_sha256, fact_ids=proposal.fact_ids,
            summary=proposal.summary, generator_version=proposal.generator_version,
        )
        record = _record(
            action, ActionExecutionStatus.CANDIDATE_CREATED, proposal.summary, usage=proposal.usage,
            output_asset_id=asset.asset_id, base_version_id=base_version_id,
            new_version_id=version.version_id, generator_version=proposal.generator_version,
        )
        self.assets[asset.asset_id] = asset
        self.patches.append(patch)
        return record


class EntityActionExecutor:
    """逐项执行计划，输出隔离候选快照；不更新已接受快照。"""

    def __init__(
        self,
        *,
        patch_generator: PatchGenerator | None = None,
        action_generators: Mapping[str, PatchGenerator] | None = None,
        budget: BudgetTracker | None = None,
        allow_existing_asset_edits: bool = True,
    ):
        self._budget = budget
        self._patch_generator = patch_generator
        self._action_generators = dict(action_generators or {})
        self.allow_existing_asset_edits = allow_existing_asset_edits

    async def execute(
        self,
        *,
        task,
        plan: EntityOptimizationPlan,
        proposals: Mapping[str, PatchProposal] | None = None,
        now: datetime | None = None,
    ) -> EntityExecutionResult:
        if plan.task_id != task.task_id:
            raise ValueError("计划与任务 ID 不一致")
        if now is not None and now.tzinfo is None:
            raise ValueError("执行时间必须包含时区")
        # 旧计划即使曾通过校验，也不能突破当前冻结任务的硬上限。
        checked = plan.model_dump(round_trip=True)
        EntityOptimizationPlan.model_validate({**checked, "budget_limits": task.budget})
        timestamp = now or datetime.now(timezone.utc)
        proposals = dict(proposals or {})
        action_by_id = {action.action_id: action for action in plan.actions}
        allow_existing_asset_edits = (
            self.allow_existing_asset_edits
            and plan.existing_asset_edits_enabled
        )
        unknown_proposals = set(proposals) - set(action_by_id)
        if unknown_proposals:
            raise ValueError(
                "直接补丁引用了计划外行动："
                + ", ".join(sorted(unknown_proposals))
            )
        for action_id in proposals:
            if action_by_id[action_id].edit_tool is not None:
                raise ValueError("已冻结编辑工具的行动不能注入直接补丁")
            if action_by_id[action_id].action_type not in {
                PlanActionType.EDIT_EXISTING_ASSET,
                PlanActionType.CREATE_ASSET,
            }:
                raise ValueError("只有编辑或新建行动可以接收直接补丁")
        batch = _Batch(task, plan.plan_id, timestamp, allow_existing_asset_edits)
        records = {}
        for action in plan.actions:
            if any(key not in records or (records[key].status not in _SUCCESS
                                          and records[key].reason != "no_content_change")
                   for key in action.depends_on_action_ids):
                result = _skip(action, "dependency_not_completed", "前置行动未成功，跳过当前行动。")
            else:
                result = await self._dispatch(batch, action, proposals.get(action.action_id))
            records[action.action_id] = result
        # 混合计划里已达目标的行动不阻塞其他候选。全部无变更仍走原观察分支。
        if batch.patches:
            for key, record in records.items():
                if record.reason == "no_content_change":
                    records[key] = record.model_copy(update={"status": ActionExecutionStatus.OBSERVED})
        return self._finish(batch, plan, tuple(records.values()))

    def _local_usage(self, *, tool: bool) -> ResourceUsage:
        if self._budget is not None:
            self._budget.consume_round()
            if tool:
                self._budget.consume_tool_call()
        return ResourceUsage(rounds_used=1, tool_calls_used=int(tool))

    async def _dispatch(self, batch: _Batch, action: PlanAction, proposal: PatchProposal | None):
        task, kind = batch.task, action.action_type
        editing = kind == PlanActionType.EDIT_EXISTING_ASSET
        if editing and not batch.allow_edits:
            return _skip(action, "existing_asset_edits_disabled", "本实验配置关闭已有网页编辑。")
        if EntityAction(kind.value) not in task.allowed_actions:
            return _skip(action, "action_not_allowed", f"任务未允许行动 {kind.value}。")
        if kind == PlanActionType.OBSERVE:
            return _record(action, ActionExecutionStatus.OBSERVED, "保持现状；不修改任何资产或公开语料。")

        asset = batch.assets.get(action.target_asset_id)
        if editing or kind == PlanActionType.EXTERNAL_CORRECTION:
            if asset is None:
                return _failure(action, "asset_not_found", "行动的目标资产不在当前快照。")
            if editing:
                try:
                    require_editable_asset(task, asset.asset_id)
                except AssetModificationDenied as exc:
                    return _skip(action, "permission_denied", "未通过显式授权检查：" + str(exc))
            elif not asset.public_readable or asset.control != AssetControl.EXTERNAL_READ_ONLY:
                return _failure(action, "invalid_target_control", "第三方纠错工单只能指向外部只读资产。")
        facts = batch.resolve_facts(action)
        if not facts:
            return _failure(action, "facts_not_available", "行动缺少当前有效的批准事实。")
        needs_tool = kind != PlanActionType.COLLECT_EVIDENCE
        if proposal is None and (action.budget_cap.max_rounds < 1 or
                                 (needs_tool and action.budget_cap.max_tool_calls < 1)):
            return _failure(action, "action_budget_exceeded", "行动预算不足，未调用生成器。")

        if kind == PlanActionType.COLLECT_EVIDENCE:
            usage = self._local_usage(tool=False)
            request = evidence_request(task.task_id, batch.plan_id, action, facts)
            batch.requests.append(request)
            return _record(action, ActionExecutionStatus.ARTIFACT_CREATED,
                           "生成补证请求草稿，尚未发送，不改变公开语料。",
                           artifact_id=request.request_id, usage=usage)
        if kind == PlanActionType.EXTERNAL_CORRECTION:
            usage = self._local_usage(tool=True)
            ticket = correction_ticket(task.task_id, batch.plan_id, action, asset, facts)
            batch.tickets.append(ticket)
            return _record(action, ActionExecutionStatus.ARTIFACT_CREATED,
                           "生成第三方纠错工单草稿，未发送，不改变冻结语料。",
                           artifact_id=ticket.ticket_id, usage=usage)

        if proposal is None:
            if editing:
                generator = self._action_generators.get(action.action_id, self._patch_generator)
                if generator is None:
                    if action.excerpts:
                        generator = ExcerptGenerator()
                    elif action.edit_tool is None:
                        generator = ApprovedFactInsertionGenerator()
                    elif action.edit_tool in LOCAL_EDIT_TOOLS:
                        generator = local_generator(action.edit_tool)
                    else:
                        return _failure(action, "missing_editor", "缺少冻结的模型编辑器。")
                selected = generator_tool(generator)
                if (bool(action.excerpts) != (type(generator) is ExcerptGenerator)
                        or (action.edit_tool is not None and selected != action.edit_tool)
                        or (task.allowed_edit_tools is not None and selected not in task.allowed_edit_tools)):
                    return _skip(action, "permission_denied", "编辑器与任务或行动授权不一致。")
                local = is_local_generator(generator)
                usage = self._local_usage(tool=True) if local else None
                try:
                    proposal = await generate_edit(generator, task, action, asset, facts, batch.assets.values())
                except AssetModificationDenied as exc:
                    return _skip(action, "permission_denied", str(exc))
                except PatchGenerationError as exc:
                    return _failure(action, "patch_generation_failed", str(exc), usage or exc.usage)
                except Exception as exc:
                    return _failure(action, "patch_generation_failed", f"{type(exc).__name__}: {exc}", usage)
                if local:
                    proposal = proposal.model_copy(update={"usage": usage})
            elif kind == PlanActionType.CREATE_ASSET:
                proposal = propose_faq(task, facts, self._local_usage(tool=True))
            else:
                return _failure(action, "unsupported_action_type", "执行器不支持该行动类型。")

        # 直接传入的补丁保留原用量，与现场生成的提案走同一准入检查。
        if not proposal.fact_ids or not set(proposal.fact_ids) <= set(action.fact_ids):
            return _failure(action, "proposal_fact_scope_mismatch", "补丁使用了行动事实范围之外的批准事实。",
                            proposal.usage)
        if not _usage_within_cap(proposal.usage, action.budget_cap):
            return _failure(action, "action_budget_exceeded", "补丁生成用量超过该行动的预算上限。",
                            proposal.usage)
        if editing:
            if proposal.content.strip() == asset.active_version.content.strip():
                return _skip(action, "no_content_change", "生成内容与当前版本相同，不创建新版本。", proposal.usage)
            try:
                updated = apply_edit(asset, proposal, batch.timestamp)
            except ValueError as exc:
                return _failure(action, "version_id_collision", str(exc), proposal.usage)
            return batch.accept(action, proposal, updated, base_version_id=asset.active_version_id)
        if any(item.kind == "faq" and item.public_readable and item.active_version.content == proposal.content
               and set(item.fact_ids) == set(proposal.fact_ids) for item in batch.assets.values()):
            return _skip(action, "no_content_change", "同一批准问答已存在，不重复新建。", proposal.usage)
        created = create_asset(task.task_id, batch.plan_id, action, facts, proposal, batch.timestamp)
        if created.asset_id in batch.assets:
            return _failure(action, "asset_id_collision", "新建资产 ID 与当前快照冲突。", proposal.usage)
        return batch.accept(action, proposal, created)

    def _finish(self, batch: _Batch, plan: EntityOptimizationPlan, actions: tuple[ActionExecution, ...]):
        task = batch.task
        allow_existing_asset_edits = batch.allow_edits
        errors = [f"{a.action_id}: {a.error}" for a in actions if a.error]
        if not actions:
            batch_status = ExecutionBatchStatus.NO_ACTION
        elif all(action.status in _SUCCESS for action in actions):
            batch_status = ExecutionBatchStatus.COMPLETED
        elif any(action.status in _SUCCESS for action in actions):
            batch_status = ExecutionBatchStatus.PARTIAL
        elif any(
            action.status == ActionExecutionStatus.FAILED for action in actions
        ):
            batch_status = ExecutionBatchStatus.FAILED
        else:
            batch_status = ExecutionBatchStatus.SKIPPED
        total_usage = ResourceUsage(
            rounds_used=sum(item.resource_usage.rounds_used for item in actions),
            tool_calls_used=sum(
                item.resource_usage.tool_calls_used for item in actions
            ),
            model_calls_used=sum(
                item.resource_usage.model_calls_used for item in actions
            ),
            tokens_used=sum(
                item.resource_usage.tokens_used for item in actions
            ),
            cost_used_cny=sum(
                (item.resource_usage.cost_used_cny for item in actions),
                Decimal("0"),
            ),
        )
        execution_id = "exec-" + sha256_text(
            "|".join(
                [
                    task.task_id,
                    plan.plan_id,
                    str(allow_existing_asset_edits),
                    *(action.model_dump_json() for action in actions),
                ]
            )
        )[:20]
        has_candidate = any(
            action.status == ActionExecutionStatus.CANDIDATE_CREATED
            for action in actions
        )
        candidate_snapshot = None
        if has_candidate:
            candidate_snapshot = KnowledgeSnapshot(
                snapshot_id=(
                    f"{task.snapshot.snapshot_id}:candidate:{execution_id[5:]}"
                ),
                captured_at=batch.timestamp,
                catalog=task.snapshot.catalog,
                facts=task.snapshot.facts,
                assets=tuple(batch.assets.values()),
            )
        verification_ready = (
            batch_status == ExecutionBatchStatus.COMPLETED
            and candidate_snapshot is not None
        )
        failed_or_skipped = [
            action
            for action in actions
            if action.status
            in {
                ActionExecutionStatus.FAILED,
                ActionExecutionStatus.SKIPPED,
            }
        ]
        stop_reason = (
            failed_or_skipped[0].reason if failed_or_skipped else None
        )
        summary = self._summary(
            batch_status,
            actions,
            verification_ready,
            allow_existing_asset_edits,
        )
        return EntityExecutionResult(
            execution_id=execution_id,
            task_id=task.task_id,
            plan_id=plan.plan_id,
            plan_status=plan.status,
            status=batch_status,
            existing_asset_edits_enabled=allow_existing_asset_edits,
            actions=actions,
            candidate_snapshot=candidate_snapshot,
            verification_ready=verification_ready,
            accepted_snapshot_id=task.snapshot.snapshot_id,
            accepted_snapshot_unchanged=True,
            patch_records=tuple(batch.patches),
            evidence_requests=tuple(batch.requests),
            correction_tickets=tuple(batch.tickets),
            resource_usage=total_usage,
            errors=tuple(errors),
            stop_reason=stop_reason,
            summary=summary,
        )

    @staticmethod
    def _summary(
        status: ExecutionBatchStatus,
        actions: Sequence[ActionExecution],
        verification_ready: bool,
        allow_existing_asset_edits: bool,
    ) -> str:
        if status == ExecutionBatchStatus.NO_ACTION:
            return "计划无行动，未改变任何资产。"
        if status == ExecutionBatchStatus.COMPLETED:
            if verification_ready:
                return (
                    f"完成 {len(actions)} 项行动并生成隔离候选快照，"
                    "尚未更新已接受快照，等待独立核验。"
                )
            return f"完成 {len(actions)} 项行动，未生成可核验候选快照。"
        if status == ExecutionBatchStatus.PARTIAL:
            return (
                f"行动部分完成：{len(actions)} 项中 "
                f"{sum(item.status in {ActionExecutionStatus.CANDIDATE_CREATED, ActionExecutionStatus.ARTIFACT_CREATED, ActionExecutionStatus.OBSERVED} for item in actions)} "
                "项成功；候选不可直接进入复测，已接受快照未改变。"
            )
        if status == ExecutionBatchStatus.FAILED:
            return "行动全部失败，未生成候选，已接受快照未改变。"
        return "行动全部跳过，未修改任何资产。"
