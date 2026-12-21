"""T08：整组资产、变体链、受保护字段和跨来源一致性核验与回滚。"""
from __future__ import annotations

import re
from typing import Protocol, Sequence

from bs4 import BeautifulSoup

from geo_platform.agents.contracts import VerificationDecision
from geo_platform.agents.verification_agent import (
    SENSITIVE_CLAIMS,
    UNIVERSAL_SCOPE_TERMS,
)
from geo_platform.core import Fact, FactVisibility, sha256_text
from geo_platform.knowledge import (
    AssetControl,
    AssetKind,
    EntityOptimizationTask,
    InformationAsset,
    KnowledgeSnapshot,
)
from geo_platform.llm import (
    BudgetExceeded,
    BudgetLedger,
    BudgetTracker,
)
from geo_platform.measurement import (
    RetestApproval,
    RetestIndexSummary,
    RetrievalConfig,
    build_frozen_corpus,
)
from geo_platform.measurement.retrieval import (
    find_value_occurrences,
    render_asset_text,
    value_has_positive_occurrence,
)

from .entity_execution import (
    ActionExecutionStatus,
    EntityExecutionResult,
    ExecutionBatchStatus,
)
from .entity_plan import PlanActionType
from .entity_verification import (
    GroupVerificationFinding,
    GroupVerificationResult,
    GroupVerificationStatus,
    RollbackRecord,
)


class GroupSemanticVerifier(Protocol):
    verifier_version: str

    async def verify(
        self,
        *,
        task: EntityOptimizationTask,
        accepted_snapshot: KnowledgeSnapshot,
        candidate_snapshot: KnowledgeSnapshot,
        execution: EntityExecutionResult,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> VerificationDecision: ...


def _numeric_tokens(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def _number_unit_tokens(text: str) -> set[str]:
    return set(
        re.findall(
            r"\d+(?:\.\d+)?\s*(?:万元|元|%|周|天|年|月|小时|家|名|个)",
            text,
        )
    )


def _hrefs(html: str) -> set[str]:
    return {
        item["href"]
        for item in BeautifulSoup(html, "html.parser").find_all("a", href=True)
    }


def _normalized(value: str) -> str:
    return " ".join(value.split()).casefold()


def _new_terms(
    candidate_text: str,
    accepted_text: str,
    facts: Sequence[Fact],
    terms: Sequence[str],
) -> list[str]:
    supplied = accepted_text
    for fact in facts:
        supplied += "\n" + fact.value
        supplied += "\n" + "\n".join(fact.conditions)
        supplied += "\n" + (fact.applies_to_version or "")
    folded = supplied.casefold()
    return [
        term
        for term in terms
        if term.casefold() in candidate_text.casefold()
        and term.casefold() not in folded
    ]


def _related_entities(task: EntityOptimizationTask, starts: Sequence[str]) -> set[str]:
    adjacency: dict[str, set[str]] = {}
    for relation in task.snapshot.catalog.relations:
        adjacency.setdefault(relation.source_id, set()).add(relation.target_id)
        adjacency.setdefault(relation.target_id, set()).add(relation.source_id)
    visited = set(starts)
    pending = list(starts)
    while pending:
        current = pending.pop()
        for neighbour in adjacency.get(current, ()):
            if neighbour not in visited:
                visited.add(neighbour)
                pending.append(neighbour)
    return visited


class EntityGroupVerifier:
    def __init__(
        self,
        *,
        semantic_verifier: GroupSemanticVerifier | None = None,
        retrieval_config: RetrievalConfig | None = None,
        require_semantic: bool = False,
    ):
        self._semantic_verifier = semantic_verifier
        self._retrieval_config = retrieval_config or RetrievalConfig()
        self._require_semantic = require_semantic

    @staticmethod
    def _index(corpus) -> RetestIndexSummary:
        return RetestIndexSummary(
            corpus_id=corpus.corpus_id,
            snapshot_id=corpus.source_snapshot_id,
            source_snapshot_sha256=corpus.source_snapshot_sha256,
            config_version=corpus.config.version,
            document_count=len(corpus.documents),
            chunk_count=sum(len(document.chunks) for document in corpus.documents),
        )

    @staticmethod
    def _changed_asset_ids(
        accepted: KnowledgeSnapshot, candidate: KnowledgeSnapshot
    ) -> tuple[str, ...]:
        accepted_assets = {item.asset_id: item for item in accepted.assets}
        candidate_assets = {item.asset_id: item for item in candidate.assets}
        changed = {
            asset_id
            for asset_id in set(accepted_assets) | set(candidate_assets)
            if accepted_assets.get(asset_id) != candidate_assets.get(asset_id)
        }
        return tuple(sorted(changed))

    @staticmethod
    def _finding(
        code: str,
        message: str,
        *,
        asset_id: str | None = None,
        fact_id: str | None = None,
        version_id: str | None = None,
    ) -> GroupVerificationFinding:
        return GroupVerificationFinding(
            code=code,
            message=message,
            asset_id=asset_id,
            fact_id=fact_id,
            version_id=version_id,
        )

    def _deterministic_checks(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        candidate: KnowledgeSnapshot,
    ) -> tuple[list[GroupVerificationFinding], tuple[str, ...]]:
        accepted = task.snapshot
        findings: list[GroupVerificationFinding] = []
        if candidate.catalog != accepted.catalog:
            findings.append(
                self._finding(
                    "catalog_changed",
                    "候选快照改变了实体目录或别名关系。",
                )
            )
        if candidate.facts != accepted.facts:
            findings.append(
                self._finding(
                    "facts_changed",
                    "候选快照改变了事实修订、证据或审核快照。",
                )
            )
        accepted_assets = {item.asset_id: item for item in accepted.assets}
        candidate_assets = {item.asset_id: item for item in candidate.assets}
        eligible = {item.fact_id: item for item in task.facts_for_generation()}
        actions = {item.action_id: item for item in execution.actions}
        candidate_actions = [
            item
            for item in execution.actions
            if item.status == ActionExecutionStatus.CANDIDATE_CREATED
        ]
        patches_by_action = {
            item.action_id: item for item in execution.patch_records
        }
        candidate_action_ids = {item.action_id for item in candidate_actions}
        if candidate_action_ids != set(patches_by_action):
            findings.append(
                self._finding(
                    "patch_action_mismatch",
                    "候选行动与补丁记录不能一一对应。",
                )
            )
        expected_new = {
            action.output_asset_id
            for action in candidate_actions
            if action.target_asset_id is None and action.output_asset_id is not None
        }
        new_asset_ids = set(candidate_assets) - set(accepted_assets)
        if new_asset_ids != expected_new:
            findings.append(
                self._finding(
                    "undeclared_new_asset",
                    "候选快照新增资产与计划中的新建行动不一致。",
                )
            )
        deleted = set(accepted_assets) - set(candidate_assets)
        if deleted:
            findings.append(
                self._finding(
                    "asset_deleted",
                    "候选快照删除了已接受资产：" + ", ".join(sorted(deleted)),
                )
            )
        for action in candidate_actions:
            patch = patches_by_action.get(action.action_id)
            if patch is None:
                continue
            if patch.action_id != action.action_id:
                findings.append(
                    self._finding(
                        "patch_action_mismatch",
                        "补丁行动 ID 不一致。",
                        asset_id=patch.asset_id,
                    )
                )
            if action.action_type == PlanActionType.EDIT_EXISTING_ASSET:
                if (
                    patch.change_kind != "edited"
                    or patch.asset_id != action.target_asset_id
                    or patch.asset_id != action.output_asset_id
                ):
                    findings.append(
                        self._finding(
                            "patch_action_mismatch",
                            "编辑行动与补丁资产/类型不一致。",
                            asset_id=patch.asset_id,
                        )
                    )
            elif action.action_type == PlanActionType.CREATE_ASSET:
                if (
                    patch.change_kind != "created"
                    or patch.asset_id != action.output_asset_id
                    or action.target_asset_id is not None
                ):
                    findings.append(
                        self._finding(
                            "patch_action_mismatch",
                            "新建行动与补丁资产/类型不一致。",
                            asset_id=patch.asset_id,
                        )
                    )
            else:
                findings.append(
                    self._finding(
                        "patch_action_mismatch",
                        "非编辑/新建行动不能产生候选补丁。",
                        asset_id=patch.asset_id,
                    )
                )
            if patch.new_version_id != action.new_version_id:
                findings.append(
                    self._finding(
                        "patch_version_mismatch",
                        "行动新版本与补丁新版本不一致。",
                        asset_id=patch.asset_id,
                    )
                )
            if action.base_version_id != patch.base_version_id:
                findings.append(
                    self._finding(
                        "patch_version_mismatch",
                        "行动基础版本与补丁基础版本不一致。",
                        asset_id=patch.asset_id,
                    )
                )
            if not patch.fact_ids or not set(patch.fact_ids) <= set(action.fact_ids):
                findings.append(
                    self._finding(
                        "patch_fact_scope_mismatch",
                        "补丁事实不在行动授权事实范围内。",
                        asset_id=patch.asset_id,
                    )
                )
        patches_by_asset: dict[str, list] = {}
        for patch in execution.patch_records:
            patches_by_asset.setdefault(patch.asset_id, []).append(patch)
        changed_ids = set(patches_by_asset) | new_asset_ids
        for asset_id, accepted_asset in accepted_assets.items():
            candidate_asset = candidate_assets.get(asset_id)
            if candidate_asset is None:
                continue
            patches = patches_by_asset.get(asset_id, [])
            if not patches:
                if candidate_asset != accepted_asset:
                    findings.append(
                        self._finding(
                            "unexpected_asset_change",
                            "没有对应补丁但资产发生改变。",
                            asset_id=asset_id,
                        )
                    )
                continue
            metadata_changed = accepted_asset.model_dump(
                exclude={"versions", "active_version_id"}
            ) != candidate_asset.model_dump(
                exclude={"versions", "active_version_id"}
            )
            if metadata_changed:
                findings.append(
                    self._finding(
                        "metadata_changed",
                        "已有资产的标题、主体、权限或公开元数据被改变。",
                        asset_id=asset_id,
                    )
                )
            old_versions = accepted_asset.versions
            new_versions = candidate_asset.versions
            if (
                len(new_versions) < len(old_versions)
                or new_versions[: len(old_versions)] != old_versions
            ):
                findings.append(
                    self._finding(
                        "version_history_changed",
                        "已有版本历史被删除或改写。",
                        asset_id=asset_id,
                    )
                )
            appended = new_versions[len(old_versions) :]
            if len(appended) != len(patches):
                findings.append(
                    self._finding(
                        "version_count_mismatch",
                        "追加版本数量与补丁数量不一致。",
                        asset_id=asset_id,
                    )
                )
            base_version = accepted_asset.active_version_id
            for patch, version in zip(patches, appended):
                if patch.change_kind != "edited":
                    findings.append(
                        self._finding(
                            "patch_kind_mismatch",
                            "已有资产出现非编辑补丁。",
                            asset_id=asset_id,
                        )
                    )
                if patch.base_version_id != base_version:
                    findings.append(
                        self._finding(
                            "version_chain_mismatch",
                            "补丁基础版本与上一版本不衔接。",
                            asset_id=asset_id,
                            version_id=patch.new_version_id,
                        )
                    )
                if patch.new_version_id != version.version_id:
                    findings.append(
                        self._finding(
                            "version_chain_mismatch",
                            "补丁新版本未按顺序进入资产版本链。",
                            asset_id=asset_id,
                            version_id=patch.new_version_id,
                        )
                    )
                if patch.new_content_sha256 != version.content_sha256:
                    findings.append(
                        self._finding(
                            "content_hash_mismatch",
                            "补丁内容哈希与资产版本不一致。",
                            asset_id=asset_id,
                            version_id=version.version_id,
                        )
                    )
                if version.published_at is not None:
                    findings.append(
                        self._finding(
                            "unauthorized_publish",
                            "候选版本尚未获发布授权却标记为已发布。",
                            asset_id=asset_id,
                            version_id=version.version_id,
                        )
                    )
                base_version = patch.new_version_id
            if candidate_asset.active_version_id != base_version:
                findings.append(
                    self._finding(
                        "version_chain_mismatch",
                        "候选资产当前版本不是最新补丁版本。",
                        asset_id=asset_id,
                    )
                )
        for asset_id in new_asset_ids:
            asset = candidate_assets[asset_id]
            patches = patches_by_asset.get(asset_id, [])
            if len(patches) != 1 or patches[0].change_kind != "created":
                findings.append(
                    self._finding(
                        "new_asset_patch_mismatch",
                        "新资产必须来自唯一的新建补丁。",
                        asset_id=asset_id,
                    )
                )
                continue
            patch = patches[0]
            if (
                asset.kind != AssetKind.FAQ
                or asset.control != AssetControl.OWNED_EDITABLE
                or asset.visibility != FactVisibility.PUBLIC
            ):
                findings.append(
                    self._finding(
                        "new_asset_metadata_invalid",
                        "新资产必须是可编辑且进入隔离候选的 FAQ。",
                        asset_id=asset_id,
                    )
                )
            if len(asset.versions) != 1:
                findings.append(
                    self._finding(
                        "new_asset_version_count_invalid",
                        "新资产在本次行动中必须只有一个初始版本。",
                        asset_id=asset_id,
                    )
                )
            if patch.base_version_id is not None:
                findings.append(
                    self._finding(
                        "new_asset_base_version_invalid",
                        "新建补丁不能声明基础版本。",
                        asset_id=asset_id,
                    )
                )
            if asset.active_version_id != patch.new_version_id:
                findings.append(
                    self._finding(
                        "new_asset_version_mismatch",
                        "新资产当前版本不是新建补丁版本。",
                        asset_id=asset_id,
                    )
                )
            version = asset.active_version
            if (
                version.version_id != patch.new_version_id
                or version.content_sha256 != patch.new_content_sha256
            ):
                findings.append(
                    self._finding(
                        "content_hash_mismatch",
                        "新资产版本内容哈希与补丁不一致。",
                        asset_id=asset_id,
                    )
                )
            if version.published_at is not None:
                findings.append(
                    self._finding(
                        "unauthorized_publish",
                        "新建候选资产尚未获发布授权却标记为已发布。",
                        asset_id=asset_id,
                        version_id=version.version_id,
                    )
                )
            if asset.fact_ids != patch.fact_ids:
                findings.append(
                    self._finding(
                        "new_asset_fact_mismatch",
                        "新资产关联事实与补丁事实不一致。",
                        asset_id=asset_id,
                    )
                )
        # 每个已修改或新建资产：全稿内容、受保护字段与事实范围核验。
        for asset_id in sorted(changed_ids):
            asset = candidate_assets.get(asset_id)
            if asset is None:
                continue
            patches = patches_by_asset.get(asset_id, [])
            fact_ids = sorted(
                {fid for patch in patches for fid in patch.fact_ids}
            )
            facts: list[Fact] = []
            if not fact_ids:
                findings.append(
                    self._finding(
                        "missing_fact_basis",
                        "候修改没有关联批准事实依据。",
                        asset_id=asset_id,
                    )
                )
            for fact_id in fact_ids:
                fact = eligible.get(fact_id)
                if fact is None:
                    findings.append(
                        self._finding(
                            "fact_not_eligible",
                            "补丁引用了非当前有效批准公开事实。",
                            asset_id=asset_id,
                            fact_id=fact_id,
                        )
                    )
                    continue
                component = _related_entities(
                    task, asset.subject_entity_ids
                )
                if fact.entity_id not in component:
                    findings.append(
                        self._finding(
                            "fact_subject_mismatch",
                            "事实主体与目标资产的主体范围不一致。",
                            asset_id=asset_id,
                            fact_id=fact_id,
                        )
                    )
                facts.append(fact)
            accepted_asset = accepted_assets.get(asset_id)
            accepted_html = (
                accepted_asset.active_version.content
                if accepted_asset is not None
                else ""
            )
            accepted_text = (
                render_asset_text(accepted_html) if accepted_html else ""
            )
            candidate_html = asset.active_version.content
            candidate_text = render_asset_text(candidate_html)
            if not candidate_text:
                findings.append(
                    self._finding(
                        "empty_candidate_asset",
                        "候选资产无法提取有效正文。",
                        asset_id=asset_id,
                    )
                )
                continue
            accepted_hrefs = _hrefs(accepted_html)
            candidate_hrefs = _hrefs(candidate_html)
            missing_links = sorted(accepted_hrefs - candidate_hrefs)
            if missing_links:
                findings.append(
                    self._finding(
                        "deleted_link",
                        "候选稿删除了原始链接：" + ", ".join(missing_links),
                        asset_id=asset_id,
                    )
                )
            allowed_link_parts: list[str] = []
            for fact in facts:
                allowed_link_parts.extend(
                    [
                        fact.value,
                        *fact.conditions,
                        fact.applies_to_version or "",
                        fact.source_ref or "",
                    ]
                )
            allowed_link_text = "\n".join(allowed_link_parts)
            for href in sorted(candidate_hrefs - accepted_hrefs):
                if href.startswith(("javascript:", "data:")):
                    findings.append(
                        self._finding(
                            "unapproved_link",
                            "候选稿加入不安全链接：" + href,
                            asset_id=asset_id,
                        )
                    )
                elif href not in accepted_hrefs and href not in allowed_link_text:
                    findings.append(
                        self._finding(
                            "unapproved_link",
                            "候选稿加入了没有批准依据的链接：" + href,
                            asset_id=asset_id,
                        )
                    )
            for fact in facts:
                if not value_has_positive_occurrence(
                    candidate_text, fact.value
                ):
                    findings.append(
                        self._finding(
                            "fact_value_missing",
                            "候选稿没有保留补丁所依据的批准事实原值。",
                            asset_id=asset_id,
                            fact_id=fact.fact_id,
                        )
                    )
                if fact.applies_to_version and _normalized(
                    fact.applies_to_version
                ) not in _normalized(candidate_text):
                    findings.append(
                        self._finding(
                            "version_condition_missing",
                            "候选稿遗漏批准事实的适用版本限定。",
                            asset_id=asset_id,
                            fact_id=fact.fact_id,
                        )
                    )
                for condition in fact.conditions:
                    if _normalized(condition) not in _normalized(
                        candidate_text
                    ):
                        findings.append(
                            self._finding(
                                "fact_condition_missing",
                                "候选稿遗漏批准事实的限制条件：" + condition,
                                asset_id=asset_id,
                                fact_id=fact.fact_id,
                            )
                        )
            if accepted_asset is not None:
                for fact in eligible.values():
                    if value_has_positive_occurrence(
                        accepted_text, fact.value
                    ) and not value_has_positive_occurrence(
                        candidate_text, fact.value
                    ):
                        findings.append(
                            self._finding(
                                "approved_fact_removed",
                                "候选稿删除了原资产中已有的批准事实。",
                                asset_id=asset_id,
                                fact_id=fact.fact_id,
                            )
                        )
            allowed_text = accepted_text + "\n" + "\n".join(
                [
                    "\n".join(
                        [
                            fact.value,
                            *(fact.conditions),
                            fact.applies_to_version or "",
                        ]
                    )
                    for fact in facts
                ]
            )
            new_numbers = _numeric_tokens(candidate_text) - _numeric_tokens(
                allowed_text
            )
            if new_numbers:
                findings.append(
                    self._finding(
                        "unauthorized_number",
                        "候选稿出现原文和批准事实之外的新数字："
                        + ", ".join(sorted(new_numbers)),
                        asset_id=asset_id,
                    )
                )
            new_units = _number_unit_tokens(
                candidate_text
            ) - _number_unit_tokens(allowed_text)
            if new_units:
                findings.append(
                    self._finding(
                        "unauthorized_number_unit",
                        "候选稿出现原文和批准事实之外的新数字单位："
                        + ", ".join(sorted(new_units)),
                        asset_id=asset_id,
                    )
                )
            sensitive = _new_terms(
                candidate_text,
                accepted_text,
                facts,
                SENSITIVE_CLAIMS,
            )
            if sensitive:
                findings.append(
                    self._finding(
                        "unapproved_claim",
                        "候选稿新增无批准依据的声明：" + ", ".join(sensitive),
                        asset_id=asset_id,
                    )
                )
            expanded = _new_terms(
                candidate_text,
                accepted_text,
                facts,
                UNIVERSAL_SCOPE_TERMS,
            )
            if expanded:
                findings.append(
                    self._finding(
                        "expanded_scope",
                        "候选稿扩大事实适用范围：" + ", ".join(expanded),
                        asset_id=asset_id,
                    )
                )
        # 跨来源一致性：公开候选语料不得保留无版本条件事实的否定表述。
        candidate_corpus = build_frozen_corpus(
            snapshot=candidate,
            as_of=task.as_of,
            config=self._retrieval_config,
        )
        for fact in eligible.values():
            if fact.applies_to_version or fact.conditions:
                continue
            for occurrence in find_value_occurrences(
                candidate_corpus, fact.value
            ):
                if occurrence.negated:
                    findings.append(
                        self._finding(
                            "cross_source_conflict",
                            "公开候选语料仍存在与批准事实相反的表述。",
                            asset_id=occurrence.chunk.asset_id,
                            fact_id=fact.fact_id,
                        )
                    )
        unique = {
            (item.code, item.message, item.asset_id, item.fact_id, item.version_id): item
            for item in findings
        }
        ordered = tuple(
            sorted(
                unique.values(),
                key=lambda item: (
                    item.code,
                    item.asset_id or "",
                    item.fact_id or "",
                    item.message,
                ),
            )
        )
        return list(ordered), tuple(sorted(changed_ids))

    async def verify(
        self,
        *,
        task: EntityOptimizationTask,
        execution: EntityExecutionResult,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> GroupVerificationResult:
        accepted = task.snapshot
        accepted_hash = sha256_text(accepted.model_dump_json())
        retained_corpus = build_frozen_corpus(
            snapshot=accepted,
            as_of=task.as_of,
            config=self._retrieval_config,
        )
        retained_index = self._index(retained_corpus)
        task_match = (
            execution.task_id == task.task_id
            and execution.accepted_snapshot_id == accepted.snapshot_id
            and execution.accepted_snapshot_unchanged
        )
        candidate = execution.candidate_snapshot if task_match else None
        candidate_hash = (
            sha256_text(candidate.model_dump_json())
            if candidate is not None
            else None
        )
        candidate_index = None
        if candidate is not None:
            candidate_corpus = build_frozen_corpus(
                snapshot=candidate,
                as_of=task.as_of,
                config=self._retrieval_config,
            )
            candidate_index = self._index(candidate_corpus)
        findings: list[GroupVerificationFinding] = []
        execution_verifiable = (
            task_match
            and execution.status == ExecutionBatchStatus.COMPLETED
            and execution.verification_ready
            and candidate is not None
        )
        if not task_match:
            findings.append(
                self._finding(
                    "execution_snapshot_mismatch",
                    "执行结果与任务或已接受快照不一致。",
                )
            )
        elif not execution_verifiable:
            findings.append(
                self._finding(
                    "execution_not_verifiable",
                    "执行批次不完整、未就绪或缺少候选快照。",
                )
            )
        changed_ids: tuple[str, ...] = ()
        if execution_verifiable and candidate is not None:
            findings, changed_ids = self._deterministic_checks(
                task=task,
                execution=execution,
                candidate=candidate,
            )
        semantic_checked = False
        semantic_label = "none"
        if self._semantic_verifier is not None:
            semantic_label = getattr(
                self._semantic_verifier,
                "verifier_version",
                type(self._semantic_verifier).__name__,
            )
        if findings:
            status = (
                GroupVerificationStatus.ERROR
                if any(
                    item.code
                    in {
                        "execution_snapshot_mismatch",
                        "execution_not_verifiable",
                    }
                    for item in findings
                )
                else GroupVerificationStatus.REJECT
            )
        elif self._semantic_verifier is not None and candidate is not None:
            semantic_checked = True
            try:
                decision = await self._semantic_verifier.verify(
                    task=task,
                    accepted_snapshot=accepted,
                    candidate_snapshot=candidate,
                    execution=execution,
                    budget=budget,
                )
                if decision.status == "pass":
                    status = GroupVerificationStatus.PASS
                elif decision.status == "reject":
                    status = GroupVerificationStatus.REJECT
                    findings.extend(
                        self._finding("semantic_reject", reason)
                        for reason in decision.reasons
                    )
                else:
                    status = GroupVerificationStatus.REVIEW
                    findings.extend(
                        self._finding("semantic_review", reason)
                        for reason in decision.reasons
                    )
            except BudgetExceeded as exc:
                status = GroupVerificationStatus.ERROR
                findings.append(
                    self._finding(
                        "verification_budget_exhausted", str(exc)
                    )
                )
            except Exception as exc:
                status = GroupVerificationStatus.ERROR
                findings.append(
                    self._finding(
                        "semantic_verifier_error",
                        f"{type(exc).__name__}: {exc}",
                    )
                )
        elif self._require_semantic:
            status = GroupVerificationStatus.REVIEW
            findings.append(
                self._finding(
                    "semantic_verifier_required",
                    "任务要求独立语义核验，但未配置语义核验器。",
                )
            )
        else:
            status = GroupVerificationStatus.PASS
        if status == GroupVerificationStatus.PASS:
            if not execution_verifiable:
                raise RuntimeError("内部错误：不可验证执行不能通过核验")
            if candidate is None or candidate_index is None:
                raise RuntimeError("内部错误：通过核验缺少候选快照")
        findings_tuple = tuple(
            sorted(
                findings,
                key=lambda item: (
                    item.code,
                    item.asset_id or "",
                    item.fact_id or "",
                    item.message,
                ),
            )
        )
        verification_id = "verify-" + sha256_text(
            "|".join(
                [
                    task.task_id,
                    execution.plan_id,
                    execution.execution_id,
                    accepted_hash,
                    candidate_hash or "",
                    self._retrieval_config.model_dump_json(),
                    status.value,
                    semantic_label,
                    *(item.code for item in findings_tuple),
                ]
            )
        )[:20]
        approval = None
        if status == GroupVerificationStatus.PASS:
            assert candidate is not None
            assert candidate_hash is not None
            approval = RetestApproval(
                approval_id="approval-" + verification_id,
                task_id=task.task_id,
                plan_id=execution.plan_id,
                execution_id=execution.execution_id,
                accepted_snapshot_id=accepted.snapshot_id,
                accepted_snapshot_sha256=accepted_hash,
                candidate_snapshot_id=candidate.snapshot_id,
                candidate_snapshot_sha256=candidate_hash,
                verification_record_id=verification_id,
                status="approved",
            )
        rolled_back = status != GroupVerificationStatus.PASS
        rollback = None
        discarded_ids = (
            self._changed_asset_ids(accepted, candidate)
            if candidate is not None
            else ()
        )
        if rolled_back:
            reason = (
                findings_tuple[0].message
                if findings_tuple
                else "候选未通过独立核验"
            )
            rollback = RollbackRecord(
                candidate_snapshot_id=(
                    candidate.snapshot_id if candidate is not None else None
                ),
                retained_snapshot_id=accepted.snapshot_id,
                retained_snapshot_sha256=accepted_hash,
                retained_index=retained_index,
                discarded_asset_ids=discarded_ids,
                reason=reason,
            )
        summary = (
            "整组核验通过，签发批准凭据；已接受快照未改变，候选等待复测。"
            if status == GroupVerificationStatus.PASS
            else f"整组核验未通过（{status.value}）："
            f"{len(findings_tuple)} 项发现，保留已接受快照并丢弃候选。"
        )
        return GroupVerificationResult(
            verification_id=verification_id,
            task_id=task.task_id,
            plan_id=execution.plan_id,
            execution_id=execution.execution_id,
            status=status,
            execution_verifiable=execution_verifiable,
            accepted_snapshot_id=accepted.snapshot_id,
            accepted_snapshot_sha256=accepted_hash,
            candidate_snapshot_id=(
                candidate.snapshot_id if candidate is not None else None
            ),
            candidate_snapshot_sha256=candidate_hash,
            approval=approval,
            findings=findings_tuple,
            verified_asset_ids=changed_ids,
            rolled_back=rolled_back,
            rollback=rollback,
            retained_snapshot=accepted,
            retained_snapshot_sha256=accepted_hash,
            retained_index=retained_index,
            candidate_index=candidate_index,
            retrieval_config=self._retrieval_config,
            semantic_checked=semantic_checked,
            summary=summary,
        )
