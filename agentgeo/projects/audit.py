"""构造项目审计事件，保持状态变更与档案中的最后一条记录一致。"""
from __future__ import annotations

from datetime import datetime

from agentgeo.core import sha256_text

from .contracts import AuditEvent, BudgetUsage, ProjectTaskState, TaskDocument, TaskRecord


def append_event(
    document: TaskDocument,
    *,
    actor: str,
    action: str,
    from_state: ProjectTaskState | None,
    to_state: ProjectTaskState,
    at: datetime,
    note: str = "",
    details: dict[str, str] | None = None,
    task: TaskRecord | None = None,
) -> TaskDocument:
    sequence = len(document.events) + 1
    event_id = "evt-" + sha256_text(
        f"{document.task.task_id}:{sequence}:{action}:{at.isoformat()}"
    )[:16]
    event = AuditEvent(
        sequence=sequence,
        event_id=event_id,
        at=at,
        actor=actor,
        action=action,
        from_state=from_state,
        to_state=to_state,
        note=note,
        details=details or {},
    )
    return TaskDocument(
        schema_version=document.schema_version,
        task=task or document.task,
        events=(*document.events, event),
        artifacts=document.artifacts,
    )


def apply_transition(
    document: TaskDocument,
    *,
    target: ProjectTaskState,
    actor: str,
    at: datetime,
    action: str,
    note: str = "",
    details: dict[str, str] | None = None,
    paused_from_state: ProjectTaskState | None = None,
    usage: BudgetUsage | None = None,
    channel_verified: bool | None = None,
) -> TaskDocument:
    current = document.task
    task = TaskRecord(
        **{
            **current.model_dump(),
            "state": target,
            "paused_from_state": paused_from_state,
            "usage": usage if usage is not None else current.usage,
            "channel_verified": (
                channel_verified
                if channel_verified is not None
                else current.channel_verified
            ),
            "updated_at": at,
        }
    )
    return append_event(
        document,
        actor=actor,
        action=action,
        from_state=document.task.state,
        to_state=target,
        at=at,
        note=note,
        details=details,
        task=task,
    )
