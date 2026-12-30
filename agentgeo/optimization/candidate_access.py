"""执行结果、修订、核验和发布共用的候选授权与模型视图。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from agentgeo.knowledge import EntityAction, EntityOptimizationTask, model_task_view, require_editable_asset

if TYPE_CHECKING:
    from agentgeo.optimization.execution.contracts import EntityExecutionResult


def require_candidate_access(
    execution: EntityExecutionResult, task: EntityOptimizationTask, *, publish: bool = False,
) -> None:
    """即使是恢复的候选，也必须按原任务授权逐项复核。"""
    if (execution.task_id != task.task_id or execution.accepted_snapshot_id != task.snapshot.snapshot_id
            or not execution.accepted_snapshot_unchanged):
        raise PermissionError("执行记录与冻结任务不一致")
    candidate = execution.candidate_snapshot
    if candidate is None:
        raise PermissionError("没有候选快照")
    eligible = {f.fact_id for f in task.facts_for_generation()}
    for action in execution.actions:
        if (action.action_type == "edit_existing_asset" and task.allowed_edit_tools is not None
                and action.edit_tool not in task.allowed_edit_tools):
            raise PermissionError("执行记录的编辑工具超出任务授权")
    for patch in execution.patch_records:
        try:
            after = candidate.asset(patch.asset_id)
        except KeyError as exc:
            raise PermissionError("补丁资产不在候选快照中") from exc
        if not after.public_readable or not set(patch.fact_ids) <= eligible:
            raise PermissionError("候选资产或事实不属于公开优化范围")
        if patch.change_kind == "edited":
            before = require_editable_asset(task, patch.asset_id)
            if before.permissions != after.permissions or before.control != after.control:
                raise PermissionError("候选改变了冻结的资产权限")
        elif (EntityAction.CREATE_ASSET not in task.allowed_actions
              or any(a.asset_id == patch.asset_id for a in task.snapshot.assets)):
            raise PermissionError("任务未授权新建该资产")
        if publish and not after.publishable:
            raise PermissionError("候选资产未授权公开发布")
        if publish and any(
            not a.publishable for r in task.snapshot.current_fact_records()
            if r.fact.fact_id in patch.fact_ids for a in task.snapshot.evidence_assets(r)
        ):
            raise PermissionError("候选引用的事实来源未授权公开发布")


def model_inputs(
    execution: EntityExecutionResult, task: EntityOptimizationTask, model_id: str | None,
) -> tuple[EntityOptimizationTask, EntityExecutionResult]:
    """核验与修订共用相同的逐项准入。缺失一项就停止整组外发。"""
    require_candidate_access(execution, task)
    changed = {p.asset_id for p in execution.patch_records}
    edited = {p.asset_id for p in execution.patch_records if p.change_kind == "edited"}
    actions = tuple(a for a in execution.actions if a.status == "candidate_created")
    required = {key for a in actions for key in a.fact_ids}
    required.update(key for patch in execution.patch_records for key in patch.fact_ids)
    subjects = {key for a in execution.candidate_snapshot.assets if a.asset_id in changed
                for key in a.subject_entity_ids}
    relevant = {f.fact_id for f in task.facts_for_generation() if f.entity_id in subjects}
    before = model_task_view(task, model_id=model_id, asset_ids=edited, fact_ids=relevant)
    after = model_task_view(task, model_id=model_id, snapshot=execution.candidate_snapshot,
                            asset_ids=changed, fact_ids=relevant)
    if (edited != {a.asset_id for a in before.snapshot.assets}
            or changed != {a.asset_id for a in after.snapshot.assets}
            or not required <= {f.fact_id for f in before.facts_for_generation()}):
        raise PermissionError("候选或依据未授权该模型处理")
    return before, execution.with_model_view(after.snapshot, actions)
