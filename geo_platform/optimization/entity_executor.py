"""T06 行动执行：生成隔离候选、FAQ 草稿和未发送工件。"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Protocol, Sequence

from geo_platform.agents import DiagnosisDecision, OptimizationAgent
from geo_platform.agents.tool_execution import ToolExecutorPort
from geo_platform.core import (
    BudgetLimits,
    ContentVersion,
    Fact,
    FactVisibility,
    QueryItem,
    sha256_text,
)
from geo_platform.knowledge import (
    AssetControl,
    AssetKind,
    AssetModificationDenied,
    AssetVersion,
    EntityAction,
    InformationAsset,
    KnowledgeSnapshot,
    require_editable_asset,
)
from geo_platform.llm import BudgetTracker, ChatModel

from .entity_execution import (
    ActionExecution,
    ActionExecutionStatus,
    AppliedPatch,
    CorrectionTicket,
    EntityExecutionResult,
    EvidenceRequest,
    ExecutionBatchStatus,
    PatchGenerationError,
    PatchProposal,
    ResourceUsage,
)
from .entity_plan import (
    ActionBudgetCap,
    EntityOptimizationPlan,
    PlanAction,
    PlanActionType,
)


class PatchGenerator(Protocol):
    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal: ...


def _statement(fact: Fact) -> str:
    text = f"{fact.attribute}：{fact.value}"
    additions: list[str] = []
    if fact.applies_to_version:
        additions.append(f"适用版本：{fact.applies_to_version}")
    additions.extend(f"条件：{condition}" for condition in fact.conditions)
    if additions:
        text += "（" + "；".join(additions) + "）"
    return text


def _html_statement(fact: Fact) -> str:
    return html.escape(_statement(fact), quote=False)


def _insert_before_article_close(content: str, fragment: str) -> str:
    matches = list(re.finditer(r"</article\s*>", content, flags=re.IGNORECASE))
    if matches:
        index = matches[-1].start()
        return content[:index] + "\n" + fragment + "\n" + content[index:]
    return content.rstrip() + "\n" + fragment + "\n"


class ApprovedFactInsertionGenerator:
    """无模型回退：只追加已批准事实段落，不删除原页面内容。"""

    generator_version = "approved-fact-append-v1"

    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal:
        if not facts:
            raise PatchGenerationError("没有可写入的批准事实")
        items = "\n".join(
            f"<li><strong>{html.escape(fact.attribute, quote=False)}：</strong>"
            f"{_html_statement(fact)}</li>"
            for fact in facts
        )
        fragment = (
            "<section>\n<h2>已核实信息</h2>\n"
            f"<ul>\n{items}\n</ul>\n</section>"
        )
        return PatchProposal(
            content=_insert_before_article_close(
                asset.active_version.content, fragment
            ),
            summary=f"追加已批准事实说明：{action.title}",
            fact_ids=tuple(fact.fact_id for fact in facts),
            generator_version=self.generator_version,
        )


class ModelPatchGenerator:
    """复用现有内容优化 Agent 与工具，但不经过页面引用率晋升门槛。"""

    generator_version = "entity-optimization-agent-v1"

    def __init__(
        self,
        model: ChatModel,
        *,
        allowed_tools: frozenset[str] | None = None,
        agent_factory: Callable[..., Any] | None = None,
        tool_executor: ToolExecutorPort | None = None,
    ):
        self._model = model
        self._allowed_tools = allowed_tools or frozenset(
            {"entity_injection", "bluf_optimization"}
        )
        self._agent_factory = agent_factory
        self._tool_executor = tool_executor

    @staticmethod
    def _query_for_action(task, action: PlanAction) -> QueryItem:
        for query_id in action.query_ids:
            for cluster in task.intent_clusters:
                for query in cluster.queries:
                    if query.query_id == query_id:
                        return query
        return QueryItem(query_id=action.query_ids[0], text=action.title)

    @staticmethod
    def _resource_usage(snapshot) -> ResourceUsage:
        return ResourceUsage(
            rounds_used=snapshot.rounds_used,
            tool_calls_used=snapshot.tool_calls_used,
            model_calls_used=snapshot.model_calls_used,
            tokens_used=snapshot.tokens_used,
            cost_used_cny=snapshot.cost_used_cny,
        )

    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal:
        if not facts:
            raise PatchGenerationError("没有可写入的批准事实")
        cap = action.budget_cap
        if (
            cap.max_rounds < 1
            or cap.max_tool_calls < 1
            or cap.max_model_calls < 1
            or cap.max_tokens < 1
        ):
            raise PatchGenerationError("行动预算不足以执行一次受控编辑")
        limits = BudgetLimits(
            max_rounds=min(3, cap.max_rounds),
            max_tool_calls=min(6, cap.max_tool_calls),
            max_model_calls=cap.max_model_calls,
            max_tokens=cap.max_tokens,
            max_cost_cny=cap.max_cost_cny,
        )
        tracker = BudgetTracker(limits)
        tracker.consume_round()
        diagnosis = DiagnosisDecision(
            action="edit",
            root_cause="ENTITY_FACT_CORRECTION",
            explanation=action.rationale,
            key_deficiency=action.title,
            evidence="T05 行动与差距证据",
            required_fact_ids=action.fact_ids,
            severity="high" if action.critical else "medium",
        )
        current = ContentVersion.create(
            version_id=asset.active_version.version_id,
            entity_id=facts[0].entity_id,
            version_number=0,
            html=asset.active_version.content,
            created_at=datetime.now(timezone.utc),
        )
        try:
            agent = (
                self._agent_factory(model=self._model, budget=tracker)
                if self._agent_factory is not None
                else OptimizationAgent(
                    self._model, tracker, tool_executor=self._tool_executor
                )
            )
            attempt = await agent.optimize(
                query=self._query_for_action(task, action),
                current_version=current,
                diagnosis=diagnosis,
                approved_facts=tuple(facts),
                allowed_tools=self._allowed_tools,
            )
            tracker.consume_tool_call()
        except Exception as exc:
            usage = self._resource_usage(tracker.snapshot())
            raise PatchGenerationError(
                f"现有编辑能力执行失败：{type(exc).__name__}: {exc}",
                usage=usage,
            ) from exc
        usage = self._resource_usage(tracker.snapshot())
        if not attempt.facts:
            raise PatchGenerationError(
                "生成补丁没有使用批准事实", usage=usage
            )
        summary = "；".join(
            part
            for part in (
                attempt.decision.reasoning,
                *attempt.key_changes,
            )
            if part
        )
        return PatchProposal(
            content=attempt.candidate_html,
            summary=summary or f"基于批准事实修改：{action.title}",
            fact_ids=tuple(fact.fact_id for fact in attempt.facts),
            generator_version=self.generator_version,
            usage=usage,
        )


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


class EntityActionExecutor:
    """逐项执行计划，输出隔离候选快照；不更新已接受快照。"""

    def __init__(
        self,
        *,
        patch_generator: PatchGenerator | None = None,
        allow_existing_asset_edits: bool = True,
    ):
        self._patch_generator = patch_generator or ApprovedFactInsertionGenerator()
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
            if action_by_id[action_id].action_type not in {
                PlanActionType.EDIT_EXISTING_ASSET,
                PlanActionType.CREATE_ASSET,
            }:
                raise ValueError("只有编辑或新建行动可以接收直接补丁")
        eligible_facts = {
            fact.fact_id: fact for fact in task.facts_for_generation()
        }
        assets = list(task.snapshot.assets)
        execution_by_action: dict[str, ActionExecution] = {}
        patches: list[AppliedPatch] = []
        evidence_requests: list[EvidenceRequest] = []
        correction_tickets: list[CorrectionTicket] = []
        errors: list[str] = []
        success_statuses = {
            ActionExecutionStatus.CANDIDATE_CREATED,
            ActionExecutionStatus.ARTIFACT_CREATED,
            ActionExecutionStatus.OBSERVED,
        }

        def find_asset(asset_id: str | None) -> tuple[int, InformationAsset] | None:
            if asset_id is None:
                return None
            for index, asset in enumerate(assets):
                if asset.asset_id == asset_id:
                    return index, asset
            return None

        def failure(
            action: PlanAction,
            *,
            reason: str,
            error: str,
            usage: ResourceUsage | None = None,
            summary: str | None = None,
        ) -> ActionExecution:
            errors.append(f"{action.action_id}: {error}")
            return ActionExecution(
                action_id=action.action_id,
                action_type=action.action_type,
                status=ActionExecutionStatus.FAILED,
                gap_ids=action.gap_ids,
                fact_ids=action.fact_ids,
                target_asset_id=action.target_asset_id,
                target_location=action.target_location,
                budget_cap=action.budget_cap,
                resource_usage=usage or ResourceUsage(),
                reason=reason,
                error=error,
                summary=summary or f"行动失败：{error}",
            )

        def skipped(
            action: PlanAction,
            *,
            reason: str,
            summary: str,
            usage: ResourceUsage | None = None,
        ) -> ActionExecution:
            return ActionExecution(
                action_id=action.action_id,
                action_type=action.action_type,
                status=ActionExecutionStatus.SKIPPED,
                gap_ids=action.gap_ids,
                fact_ids=action.fact_ids,
                target_asset_id=action.target_asset_id,
                target_location=action.target_location,
                budget_cap=action.budget_cap,
                resource_usage=usage or ResourceUsage(),
                reason=reason,
                summary=summary,
            )

        def resolve_facts(action: PlanAction) -> tuple[Fact, ...] | None:
            if not action.fact_ids:
                return None
            try:
                return tuple(eligible_facts[fid] for fid in action.fact_ids)
            except KeyError:
                return None

        for action in plan.actions:
            dependencies = action.depends_on_action_ids
            if any(
                dependency not in execution_by_action
                or execution_by_action[dependency].status not in success_statuses
                for dependency in dependencies
            ):
                execution_by_action[action.action_id] = skipped(
                    action,
                    reason="dependency_not_completed",
                    summary="前置行动未成功，跳过当前行动。",
                )
                continue

            if action.action_type == PlanActionType.OBSERVE:
                if EntityAction.OBSERVE not in task.allowed_actions:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="action_not_allowed",
                        summary="任务未允许观察行动。",
                    )
                else:
                    execution_by_action[action.action_id] = ActionExecution(
                        action_id=action.action_id,
                        action_type=action.action_type,
                        status=ActionExecutionStatus.OBSERVED,
                        gap_ids=action.gap_ids,
                        fact_ids=action.fact_ids,
                        target_asset_id=action.target_asset_id,
                        target_location=action.target_location,
                        budget_cap=action.budget_cap,
                        summary="保持现状；不修改任何资产或公开语料。",
                    )
                continue

            if action.action_type == PlanActionType.COLLECT_EVIDENCE:
                if EntityAction.COLLECT_EVIDENCE not in task.allowed_actions:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="action_not_allowed",
                        summary="任务未允许补充证据。",
                    )
                    continue
                facts = resolve_facts(action)
                if not facts:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="facts_not_available",
                        error="补证行动缺少当前有效的批准事实。",
                    )
                    continue
                request_id = "request-" + sha256_text(
                    f"{task.task_id}|{plan.plan_id}|{action.action_id}"
                )[:16]
                statements = "；".join(_statement(fact) for fact in facts)
                request = EvidenceRequest(
                    request_id=request_id,
                    task_id=task.task_id,
                    action_id=action.action_id,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    target_asset_id=action.target_asset_id,
                    title=action.title,
                    request_text=(
                        "请为以下事实补充或确认可公开证据："
                        + statements
                        + "。当前未改变任何公开资产。"
                    ),
                    required_materials=(
                        "对应事实的原始证据、来源版本与生效日期",
                        "适用版本、适用对象和限制条件",
                        "可公开范围以及修改/发布授权确认",
                    ),
                )
                evidence_requests.append(request)
                execution_by_action[action.action_id] = ActionExecution(
                    action_id=action.action_id,
                    action_type=action.action_type,
                    status=ActionExecutionStatus.ARTIFACT_CREATED,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    target_asset_id=action.target_asset_id,
                    target_location=action.target_location,
                    artifact_id=request_id,
                    budget_cap=action.budget_cap,
                    summary="生成补证请求草稿，尚未发送，不改变公开语料。",
                )
                continue

            if action.action_type == PlanActionType.EXTERNAL_CORRECTION:
                if EntityAction.EXTERNAL_CORRECTION not in task.allowed_actions:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="action_not_allowed",
                        summary="任务未允许第三方纠错工单。",
                    )
                    continue
                located = find_asset(action.target_asset_id)
                facts = resolve_facts(action)
                if located is None:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="asset_not_found",
                        error="纠错工单目标资产不在快照中。",
                    )
                    continue
                if located[1].control != AssetControl.EXTERNAL_READ_ONLY:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="invalid_target_control",
                        error="第三方纠错工单只能指向外部只读资产。",
                    )
                    continue
                if not facts:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="facts_not_available",
                        error="纠错工单缺少当前有效的批准事实。",
                    )
                    continue
                asset = located[1]
                ticket_id = "ticket-" + sha256_text(
                    f"{task.task_id}|{plan.plan_id}|{action.action_id}"
                )[:16]
                ticket = CorrectionTicket(
                    ticket_id=ticket_id,
                    task_id=task.task_id,
                    action_id=action.action_id,
                    target_asset_id=asset.asset_id,
                    source_url=asset.source_url,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    title=action.title,
                    issue_summary=(
                        action.rationale + " " + action.risk_notes
                    ),
                    requested_change=(
                        "请来源方核对当前版本，并按批准事实修正冲突表述；"
                        "工单仅生成草稿，不自动发布或修改第三方页面。"
                    ),
                    fact_statements=tuple(_statement(fact) for fact in facts),
                )
                correction_tickets.append(ticket)
                execution_by_action[action.action_id] = ActionExecution(
                    action_id=action.action_id,
                    action_type=action.action_type,
                    status=ActionExecutionStatus.ARTIFACT_CREATED,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    target_asset_id=action.target_asset_id,
                    target_location=action.target_location,
                    artifact_id=ticket_id,
                    budget_cap=action.budget_cap,
                    summary="生成第三方纠错工单草稿，未发送，不改变冻结语料。",
                )
                continue

            if action.action_type == PlanActionType.EDIT_EXISTING_ASSET:
                if not allow_existing_asset_edits:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="existing_asset_edits_disabled",
                        summary="本实验配置关闭已有网页编辑。",
                    )
                    continue
                if not action.target_asset_id:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="missing_target_asset",
                        error="编辑行动缺少目标资产。",
                    )
                    continue
                located = find_asset(action.target_asset_id)
                if located is None:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="asset_not_found",
                        error="编辑行动的目标资产不在当前快照。",
                    )
                    continue
                try:
                    require_editable_asset(task, action.target_asset_id)
                except AssetModificationDenied as exc:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="permission_denied",
                        summary="未通过显式授权检查：" + str(exc),
                    )
                    continue
                facts = resolve_facts(action)
                if not facts:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="facts_not_available",
                        error="编辑行动缺少当前有效的批准事实。",
                    )
                    continue
                index, asset = located
                try:
                    proposal = proposals.get(action.action_id)
                    if proposal is None:
                        proposal = await self._patch_generator.generate(
                            task=task,
                            action=action,
                            asset=asset,
                            facts=facts,
                        )
                except PatchGenerationError as exc:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="patch_generation_failed",
                        error=str(exc),
                        usage=exc.usage,
                    )
                    continue
                except Exception as exc:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="patch_generation_failed",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    continue
                if not proposal.fact_ids or not set(proposal.fact_ids) <= set(
                    action.fact_ids
                ):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="proposal_fact_scope_mismatch",
                        error="补丁使用了行动事实范围之外的批准事实。",
                        usage=proposal.usage,
                    )
                    continue
                if not _usage_within_cap(proposal.usage, action.budget_cap):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="action_budget_exceeded",
                        error="补丁生成用量超过该行动的预算上限。",
                        usage=proposal.usage,
                    )
                    continue
                base_version = asset.active_version
                if proposal.content.strip() == base_version.content.strip():
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="no_content_change",
                        summary="生成内容与当前版本相同，不创建新版本。",
                        usage=proposal.usage,
                    )
                    continue
                version_id = (
                    f"{base_version.version_id}:edit-"
                    f"{sha256_text(proposal.content)[:10]}"
                )
                if any(item.version_id == version_id for item in asset.versions):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="version_id_collision",
                        error="生成的新版本 ID 已存在。",
                        usage=proposal.usage,
                    )
                    continue
                new_version = AssetVersion.create(
                    version_id=version_id,
                    content=proposal.content,
                    captured_at=timestamp,
                    published_at=None,
                )
                new_asset = asset.model_copy(
                    update={
                        "versions": (*asset.versions, new_version),
                        "active_version_id": version_id,
                    }
                )
                assets[index] = new_asset
                patch = AppliedPatch(
                    patch_id="patch-" + sha256_text(
                        f"{action.action_id}|{version_id}"
                    )[:16],
                    action_id=action.action_id,
                    change_kind="edited",
                    asset_id=new_asset.asset_id,
                    base_version_id=base_version.version_id,
                    new_version_id=version_id,
                    new_content_sha256=new_version.content_sha256,
                    fact_ids=proposal.fact_ids,
                    summary=proposal.summary,
                    generator_version=proposal.generator_version,
                )
                patches.append(patch)
                execution_by_action[action.action_id] = ActionExecution(
                    action_id=action.action_id,
                    action_type=action.action_type,
                    status=ActionExecutionStatus.CANDIDATE_CREATED,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    target_asset_id=new_asset.asset_id,
                    base_version_id=base_version.version_id,
                    new_version_id=version_id,
                    output_asset_id=new_asset.asset_id,
                    budget_cap=action.budget_cap,
                    resource_usage=proposal.usage,
                    generator_version=proposal.generator_version,
                    summary=proposal.summary,
                )
                continue

            if action.action_type == PlanActionType.CREATE_ASSET:
                if EntityAction.CREATE_ASSET not in task.allowed_actions:
                    execution_by_action[action.action_id] = skipped(
                        action,
                        reason="action_not_allowed",
                        summary="任务未允许新建独立资产。",
                    )
                    continue
                facts = resolve_facts(action)
                if not facts:
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="facts_not_available",
                        error="新建行动缺少当前有效的批准事实。",
                    )
                    continue
                proposal = proposals.get(action.action_id)
                if proposal is None:
                    article_title = "、".join(
                        dict.fromkeys(fact.attribute for fact in facts)
                    )
                    subject_names = "、".join(
                        dict.fromkeys(
                            task.snapshot.entity(fact.entity_id).canonical_name
                            for fact in facts
                        )
                    )
                    sections = "\n".join(
                        f"<section><h2>{html.escape(fact.attribute, quote=False)}</h2>"
                        f"<p>{_html_statement(fact)}</p></section>"
                        for fact in facts
                    )
                    proposal = PatchProposal(
                        content=(
                            f"<article><h1>{html.escape(subject_names, quote=False)} "
                            f"FAQ：{html.escape(article_title, quote=False)}</h1>\n"
                            f"{sections}\n</article>"
                        ),
                        summary=f"按批准事实生成独立 FAQ：{article_title}",
                        fact_ids=tuple(fact.fact_id for fact in facts),
                        generator_version="approved-fact-faq-v1",
                    )
                if not proposal.fact_ids or not set(proposal.fact_ids) <= set(
                    action.fact_ids
                ):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="proposal_fact_scope_mismatch",
                        error="新建内容使用了行动事实范围之外的批准事实。",
                        usage=proposal.usage,
                    )
                    continue
                if not _usage_within_cap(proposal.usage, action.budget_cap):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="action_budget_exceeded",
                        error="新建内容生成用量超过该行动的预算上限。",
                        usage=proposal.usage,
                    )
                    continue
                asset_id = "faq-" + sha256_text(
                    f"{task.task_id}|{plan.plan_id}|{action.action_id}"
                )[:12]
                if any(item.asset_id == asset_id for item in assets):
                    execution_by_action[action.action_id] = failure(
                        action,
                        reason="asset_id_collision",
                        error="新建资产 ID 与当前快照冲突。",
                        usage=proposal.usage,
                    )
                    continue
                version_id = f"{asset_id}-v1"
                new_version = AssetVersion.create(
                    version_id=version_id,
                    content=proposal.content,
                    captured_at=timestamp,
                    published_at=None,
                )
                subject_ids = tuple(
                    dict.fromkeys(fact.entity_id for fact in facts)
                )
                article_title = "、".join(
                    dict.fromkeys(fact.attribute for fact in facts)
                )
                new_asset = InformationAsset(
                    asset_id=asset_id,
                    title="FAQ：" + article_title,
                    kind=AssetKind.FAQ,
                    control=AssetControl.OWNED_EDITABLE,
                    subject_entity_ids=subject_ids,
                    fact_ids=proposal.fact_ids,
                    source_url=None,
                    visibility=FactVisibility.PUBLIC,
                    versions=(new_version,),
                    active_version_id=version_id,
                )
                assets.append(new_asset)
                patch = AppliedPatch(
                    patch_id="patch-" + sha256_text(
                        f"{action.action_id}|{version_id}"
                    )[:16],
                    action_id=action.action_id,
                    change_kind="created",
                    asset_id=asset_id,
                    new_version_id=version_id,
                    new_content_sha256=new_version.content_sha256,
                    fact_ids=proposal.fact_ids,
                    summary=proposal.summary,
                    generator_version=proposal.generator_version,
                )
                patches.append(patch)
                execution_by_action[action.action_id] = ActionExecution(
                    action_id=action.action_id,
                    action_type=action.action_type,
                    status=ActionExecutionStatus.CANDIDATE_CREATED,
                    gap_ids=action.gap_ids,
                    fact_ids=action.fact_ids,
                    target_asset_id=action.target_asset_id,
                    target_location=action.target_location,
                    new_version_id=version_id,
                    output_asset_id=asset_id,
                    budget_cap=action.budget_cap,
                    resource_usage=proposal.usage,
                    generator_version=proposal.generator_version,
                    summary=proposal.summary,
                )
                continue

            execution_by_action[action.action_id] = failure(
                action,
                reason="unsupported_action_type",
                error="执行器不支持该行动类型。",
            )

        actions = tuple(
            execution_by_action[action.action_id] for action in plan.actions
        )
        success = {
            ActionExecutionStatus.CANDIDATE_CREATED,
            ActionExecutionStatus.ARTIFACT_CREATED,
            ActionExecutionStatus.OBSERVED,
        }
        if not actions:
            batch_status = ExecutionBatchStatus.NO_ACTION
        elif all(action.status in success for action in actions):
            batch_status = ExecutionBatchStatus.COMPLETED
        elif any(action.status in success for action in actions):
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
                captured_at=timestamp,
                catalog=task.snapshot.catalog,
                facts=task.snapshot.facts,
                assets=tuple(assets),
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
            patch_records=tuple(patches),
            evidence_requests=tuple(evidence_requests),
            correction_tickets=tuple(correction_tickets),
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
