"""M4 项目任务状态机与可审计转换。"""
from __future__ import annotations

from .contracts import ProjectTaskState


class TaskTransitionError(ValueError):
    pass


class TaskBudgetExceeded(TaskTransitionError):
    pass


CORE_TRANSITIONS: dict[ProjectTaskState, frozenset[ProjectTaskState]] = {
    ProjectTaskState.DRAFT: frozenset(
        {ProjectTaskState.APPROVED, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.APPROVED: frozenset(
        {ProjectTaskState.MEASURING, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.MEASURING: frozenset(
        {
            ProjectTaskState.ANALYZED,
            ProjectTaskState.BLOCKED,
            ProjectTaskState.CANCELLED,
        }
    ),
    ProjectTaskState.ANALYZED: frozenset(
        {
            ProjectTaskState.EDITING,
            ProjectTaskState.DIAGNOSING,
            ProjectTaskState.REPORTED,
            ProjectTaskState.CANCELLED,
        }
    ),
    ProjectTaskState.DIAGNOSING: frozenset({ProjectTaskState.PLANNING}),
    ProjectTaskState.PLANNING: frozenset({
        ProjectTaskState.GENERATING, ProjectTaskState.OBSERVING, ProjectTaskState.BLOCKED,
    }),
    ProjectTaskState.GENERATING: frozenset({
        ProjectTaskState.VERIFYING, ProjectTaskState.OBSERVING, ProjectTaskState.BLOCKED,
    }),
    ProjectTaskState.VERIFYING: frozenset({
        ProjectTaskState.GENERATING, ProjectTaskState.REVIEWING, ProjectTaskState.BLOCKED,
    }),
    ProjectTaskState.OBSERVING: frozenset({ProjectTaskState.REPORTED}),
    ProjectTaskState.DECIDING: frozenset({ProjectTaskState.REPORTED}),
    ProjectTaskState.EDITING: frozenset(
        {ProjectTaskState.REVIEWING, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.REVIEWING: frozenset(
        {
            ProjectTaskState.AWAITING_PUBLISH,
            ProjectTaskState.BLOCKED,
            ProjectTaskState.EDITING,
            ProjectTaskState.CANCELLED,
        }
    ),
    ProjectTaskState.AWAITING_PUBLISH: frozenset(
        {
            ProjectTaskState.LIVE_VERIFIED,
            ProjectTaskState.EDITING,
            ProjectTaskState.CANCELLED,
        }
    ),
    ProjectTaskState.LIVE_VERIFIED: frozenset(
        {ProjectTaskState.WAITING_RETEST, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.WAITING_RETEST: frozenset(
        {ProjectTaskState.REMEASURING, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.REMEASURING: frozenset(
        {
            ProjectTaskState.REPORTED,
            ProjectTaskState.DECIDING,
            ProjectTaskState.ANALYZED,
            ProjectTaskState.CANCELLED,
        }
    ),
    ProjectTaskState.BLOCKED: frozenset(
        {ProjectTaskState.ANALYZED, ProjectTaskState.CANCELLED}
    ),
    ProjectTaskState.REPORTED: frozenset(),
    ProjectTaskState.PAUSED: frozenset(),
    ProjectTaskState.BUDGET_EXHAUSTED: frozenset(),
    ProjectTaskState.CANCELLED: frozenset(),
}

PAUSABLE_STATES = frozenset(
    {
        ProjectTaskState.APPROVED,
        ProjectTaskState.DIAGNOSING,
        ProjectTaskState.PLANNING,
        ProjectTaskState.GENERATING,
        ProjectTaskState.VERIFYING,
        ProjectTaskState.OBSERVING,
        ProjectTaskState.DECIDING,
        ProjectTaskState.MEASURING,
        ProjectTaskState.ANALYZED,
        ProjectTaskState.EDITING,
        ProjectTaskState.REVIEWING,
        ProjectTaskState.AWAITING_PUBLISH,
        ProjectTaskState.LIVE_VERIFIED,
        ProjectTaskState.WAITING_RETEST,
        ProjectTaskState.REMEASURING,
    }
)

TERMINAL_STATES = frozenset(
    {
        ProjectTaskState.REPORTED,
        ProjectTaskState.CANCELLED,
        ProjectTaskState.BUDGET_EXHAUSTED,
    }
)


def can_transition(
    current: ProjectTaskState,
    target: ProjectTaskState,
) -> bool:
    return target in CORE_TRANSITIONS.get(current, frozenset())
