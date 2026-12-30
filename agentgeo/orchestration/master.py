"""企业主入口，掌握状态推进、授权、预算、停止与恢复。"""
from __future__ import annotations

from typing import Mapping, Sequence

from agentgeo.core import MeasurementSample, sha256_text
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.measurement import ObservedAnswer
from agentgeo.measurement.contracts import VisibilitySample
from agentgeo.projects import (
    ApprovalError,
    BudgetUsage,
    ProjectTaskService,
    ProjectTaskState as State,
    ReleaseError,
    TaskDocument,
    TaskPlan,
    TaskTransitionError,
)
from agentgeo.projects.accounting import remaining_limits

from .context import AgentType, TaskStatus, WorkflowContext, artifact
from .dispatcher import build_dispatch, dispatch
from .intake import ProductIntake
from .sandbox import Sandbox
from .scope import EntityRunScope


def _tracker(doc, scope):
    limits = remaining_limits(doc.task.usage, doc.task.plan.plan.budget, scope.task.budget)
    return BudgetTracker(limits, require_reconciliation=True) if limits is not None else None


class EnterpriseMasterAgent:
    """串行编排一轮实体任务。每个入口重新加载并核对已冻结范围。"""

    def __init__(
        self, projects: ProjectTaskService, *, approvers: frozenset[str],
        publishers: frozenset[str], models: Mapping[AgentType, ChatModel] | None = None,
        live_probe=None,
    ):
        self.projects = projects
        self.models = dict(models or {})
        self.sandbox = Sandbox(projects.store, approvers, publishers, live_probe)

    def create_product(self, intake: ProductIntake, *, actor: str) -> TaskDocument:
        plan, scope = intake.build()
        return self.create(plan=plan, scope=scope, actor=actor)

    def create(self, *, plan: TaskPlan, scope: EntityRunScope, actor: str) -> TaskDocument:
        raw = scope.model_dump_json(round_trip=True)
        scope = EntityRunScope.model_validate_json(raw)
        scope.validate_plan(plan)
        self.sandbox.check_base(plan.project.project_id, scope)
        bound = plan.model_copy(update={
            "entity_scope_sha256": sha256_text(raw),
            "project": plan.project.model_copy(update={"product_entity_id": scope.entity_id}),
        })
        return self.projects.create_task(
            task_id=scope.task.task_id, plan=bound, actor=actor, entity_scope=raw,
        )

    artifact = staticmethod(artifact)

    @property
    def _context(self) -> WorkflowContext:
        return WorkflowContext(
            models=self.models, sandbox=self.sandbox, save=self._save, start=self._start,
            dispatch=self._dispatch, tracker=_tracker,
        )

    @staticmethod
    def _require(doc, *states):
        if doc.task.state not in states:
            raise TaskTransitionError(f"当前状态 {doc.task.state.value} 不允许该操作")

    def _save(self, doc, target, action, *, artifacts=None, details=None, usage=None, actor="enterprise-master"):
        return self.projects.commit_checkpoint(
            doc.task.task_id, sequence=len(doc.events), target=target, action=action,
            entity_limits=EntityRunScope.load(doc).task.budget,
            artifacts=artifacts, details=details, usage=usage, actor=actor,
        )

    def _start(self, doc, key):
        # 先登记派发。进程在调用中断开时须人工核账，禁止无条件重放收费请求。
        if f"started/{key}" in doc.artifacts:
            raise TaskTransitionError("该阶段已派发且尚未完成，请先核账")
        return self._save(doc, doc.task.state, "dispatch_started", artifacts={
            f"started/{key}": str(len(doc.events) + 1),
        }, details={"step": key})

    async def _dispatch(self, doc, scope, role, inputs, attempt=1):
        budget = _tracker(doc, scope)
        if budget is None:
            return self._save(doc, State.BUDGET_EXHAUSTED, "budget_exhausted"), None, {}
        tools = set()
        if role == AgentType.OPTIMIZATION:
            actions = inputs["plan"].actions
            rounds = sum(a.action_type != "observe" for a in actions)
            tool_calls = sum(a.action_type not in {"observe", "collect_evidence"} for a in actions)
            if rounds > budget.limits.max_rounds or tool_calls > budget.limits.max_tool_calls:
                return self._save(doc, State.BUDGET_EXHAUSTED, "generation_budget_exhausted"), None, {}
            tools = {a.action_type.value for a in actions} & {
                a.value for a in scope.task.allowed_actions
            }
            if "edit_existing_asset" in tools:
                grants = scope.edit_permissions(doc.task.plan.plan)
                required = {a.edit_tool or scope.edit_tool for a in actions if a.action_type == "edit_existing_asset"}
                if not required <= grants:
                    return self._save(doc, State.BLOCKED, "editor_permission_denied"), None, {}
                tools.update(required)
        executor, job = build_dispatch(
            doc=doc, scope=scope, role=role, inputs=inputs, attempt=attempt,
            models=self.models, budget=budget, tools=frozenset(tools),
        )
        doc = self._start(doc, f"{role.value}/{attempt}")
        status, value, step = await dispatch(executor, job)
        if status != TaskStatus.SUCCESS:
            stop = State.BUDGET_EXHAUSTED if status == TaskStatus.BUDGET_EXCEEDED else State.BLOCKED
            return self._save(doc, stop, "dispatch_failed", **step), None, {}
        return doc, value, step

    async def prepare_samples(
        self, task_id: str, *, samples: Sequence[MeasurementSample], baseline_usage: BudgetUsage,
    ) -> TaskDocument:
        """对入库的原始样本提取断言，不重新请求测量渠道。"""
        from .workflows import baseline

        doc = self.projects.load(task_id)
        self._require(doc, State.APPROVED)
        scope = EntityRunScope.load(doc)
        doc = await baseline.import_samples(
            self._context, doc, scope, samples=samples, baseline_usage=baseline_usage,
        )
        return await self.prepare(task_id) if doc.task.state == State.ANALYZED else doc

    async def prepare_visibility(self, task_id: str, *, samples: Sequence[VisibilitySample]) -> TaskDocument:
        """只导入开发题的自然联网原答。无抽取模型时仅开放只读的产品提及观察。"""
        from .workflows import baseline

        doc = self.projects.load(task_id)
        self._require(doc, State.APPROVED)
        doc = await baseline.import_visibility(
            self._context, doc, EntityRunScope.load(doc), samples=samples, followup=False,
        )
        return await self.prepare(task_id) if doc.task.state == State.ANALYZED else doc

    async def observe_visibility(self, task_id: str, *, samples: Sequence[VisibilitySample]) -> TaskDocument:
        from .workflows import baseline

        doc = self.projects.load(task_id)
        self._require(doc, State.OBSERVING)
        return await baseline.import_visibility(
            self._context, doc, EntityRunScope.load(doc), samples=samples, followup=True,
        )

    async def prepare(
        self, task_id: str, *, answers: Sequence[ObservedAnswer] | None = None,
        baseline_usage: BudgetUsage | None = None,
    ) -> TaskDocument:
        """导入开发题原答或从最近的检查点继续，最多推进到待人工审核。"""
        from .workflows import baseline, intervention

        doc = self.projects.load(task_id)
        scope = EntityRunScope.load(doc)
        scope.validate_plan(doc.task.plan.plan)
        ctx = self._context
        if baseline.has_pending_import(doc):
            if answers is not None or baseline_usage is not None:
                raise TaskTransitionError("原始样本已入库，不能重复登记原答和用量")
            doc = await baseline.resume_import(ctx, doc, scope)
            if doc.task.state == State.REPORTED:
                return doc
        elif doc.task.state in {State.APPROVED, State.MEASURING}:
            doc = baseline.record_answers(ctx, doc, scope, answers, baseline_usage)
        elif answers is not None or baseline_usage is not None:
            raise TaskTransitionError("不能重复登记原答和用量")
        if doc.task.state == State.ANALYZED:
            doc = baseline.check_quality(ctx, doc, scope)
        if doc.task.state == State.DIAGNOSING:
            doc = await intervention.diagnose(ctx, doc, scope)
        if doc.task.state == State.PLANNING:
            doc = await intervention.plan_actions(ctx, doc, scope)
        while doc.task.state in {State.GENERATING, State.VERIFYING}:
            attempt = 1 + sum(e.action == "verification_rejected" for e in doc.events)
            if doc.task.state == State.GENERATING:
                doc = await intervention.generate(ctx, doc, scope, attempt)
            if doc.task.state == State.VERIFYING:
                doc = await intervention.verify(ctx, doc, scope, attempt)
        self._require(doc, State.REVIEWING, State.OBSERVING, State.BLOCKED, State.BUDGET_EXHAUSTED,
                      State.PAUSED, State.CANCELLED)
        return baseline.finish(ctx, doc, scope)

    def observe(self, task_id: str, *, answers: Sequence[ObservedAnswer],
                usage: BudgetUsage | None = None) -> TaskDocument:
        """只记录自然变化，不生成改稿收益、审批或发布凭据。"""
        from .workflows import baseline

        doc = self.projects.load(task_id)
        self._require(doc, State.OBSERVING)
        scope = EntityRunScope.load(doc)
        if scope.measurement_mode == "natural":
            raise TaskTransitionError("自然观察须使用 observe_visibility")
        return baseline.record_observation(self._context, doc, scope, answers, usage)

    def review(self, task_id: str, *, review_id: str, actor: str, approve: bool,
               note: str = "") -> TaskDocument:
        from .workflows import review

        doc = self.projects.load(task_id)
        self._require(doc, State.REVIEWING)
        scope = EntityRunScope.load(doc)
        if actor not in self.sandbox.approvers:
            raise ApprovalError("审核单不匹配或无审批权限")
        return review.record_review(
            self._context, doc, scope, review_id=review_id, actor=actor, approve=approve, note=note,
        )

    def publish(self, task_id: str, *, actor: str) -> TaskDocument:
        """只移动本地指针，探测失败可再次检查同一发布单。"""
        from .workflows import publication

        doc = self.projects.load(task_id)
        self._require(doc, State.AWAITING_PUBLISH, State.LIVE_VERIFIED, State.WAITING_RETEST)
        scope = EntityRunScope.load(doc)
        if scope.measurement_mode != "sandbox":
            raise ReleaseError("自然观测不能用沙箱生效记录启动干预复测")
        if actor not in self.sandbox.publishers:
            raise ReleaseError("未授权的发布人")
        return publication.publish(self._context, doc, scope, actor=actor)

    def rollback(self, task_id: str, *, actor: str, reason: str) -> TaskDocument:
        """仅人工触发当前生效发布的回滚，复核恢复指针，并保留原始建议。"""
        from .workflows import publication

        doc = self.projects.load(task_id)
        self._require(doc, State.WAITING_RETEST, State.REPORTED, State.BLOCKED)
        if actor not in self.sandbox.publishers or not reason.strip() or "release" not in doc.artifacts:
            raise ReleaseError("回滚须有生效记录、发布权限及原因")
        scope = EntityRunScope.load(doc)
        return publication.rollback(self._context, doc, scope, actor=actor, reason=reason)

    async def retest(self, task_id: str, *, answerer, judge=None) -> TaskDocument:
        """只用独立评估视图执行同题、同模型配对。完成的轮次不重复调用模型。"""
        from .workflows import decision, publication, retest, review

        doc = self.projects.load(task_id)
        self._require(doc, State.WAITING_RETEST, State.REMEASURING, State.DECIDING, State.REPORTED)
        if doc.task.state == State.REPORTED:
            return doc
        scope = EntityRunScope.load(doc)
        plan = doc.task.plan.plan
        scope.validate_plan(plan)
        if scope.measurement_mode != "sandbox":
            raise TaskTransitionError("本地语料复测仅适用于沙箱")
        if doc.task.state in {State.WAITING_RETEST, State.REMEASURING}:
            retest.check_judge(scope, plan, judge)
        ctx = self._context
        execution, verification, approvals, record = review.restore(ctx, doc, scope)

        def check_live():
            publication.check_live(ctx, doc, scope, approvals, record, execution)

        check_live()
        if doc.task.state == State.WAITING_RETEST:
            doc = self._save(doc, State.REMEASURING, "retest_admitted")
        if doc.task.state == State.REMEASURING:
            doc = await retest.remeasure(
                ctx, doc, scope, answerer=answerer, judge=judge, execution=execution,
                verification=verification, check_live=check_live,
            )
        if doc.task.state == State.DECIDING:
            return await decision.recommend(ctx, doc, scope, verification)
        return doc
