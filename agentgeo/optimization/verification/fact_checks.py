"""主体、有效事实、数值、敏感声明与适用范围规则。"""
from __future__ import annotations

import re
from collections import Counter
from typing import Sequence

from agentgeo.core import ContentVersion, Fact, VerificationDecision
from agentgeo.core.protocols import FACT_TABLE_VERSION
from agentgeo.knowledge import EntityOptimizationTask, KnowledgeSnapshot
from agentgeo.measurement.evidence.fact_binding import bind_fact
from agentgeo.measurement.evidence.text import render_asset_text
from agentgeo.optimization.execution.contracts import EntityExecutionResult

from .contracts import GroupVerificationFinding, finding
from .link_checks import check_evidence_links
from .structure_checks import check_structure
from .table_checks import check_fact_table
from .version_checks import _hrefs


def _numeric_tokens(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def _number_unit_tokens(text: str) -> set[str]:
    return set(
        re.findall(
            r"\d+(?:\.\d+)?\s*(?:万元|元|%|周|天|年|月|小时|家|名|个)",
            text,
        )
    )


SENSITIVE_CLAIMS = (
    "免费试用",
    "免费",
    "试用",
    "认证",
    "终身",
    "永久",
    "国家级认证",
    "权威认证",
    "保证",
    "100%",
)
UNIVERSAL_SCOPE_TERMS = (
    "所有版本",
    "全部版本",
    "全版本",
    "全系列",
    "所有客户",
    "任何客户",
    "任意版本",
    "所有企业",
)


def _new_page_terms(
    candidate_text: str,
    original_text: str,
    approved_facts: tuple[Fact, ...],
    terms: tuple[str, ...],
) -> list[str]:
    supplied = original_text
    for fact in approved_facts:
        supplied += "\n" + fact.display_value
        supplied += "\n" + "\n".join(fact.conditions)
    return [
        term
        for term in terms
        if term in candidate_text and term not in supplied
    ]


def _new_terms(
    candidate_text: str,
    accepted_text: str,
    facts: Sequence[Fact],
    terms: Sequence[str],
) -> list[str]:
    supplied = accepted_text
    for fact in facts:
        supplied += "\n" + fact.display_value
        supplied += "\n" + "\n".join(fact.conditions)
        supplied += "\n" + (fact.applies_to_version or "")
    folded = supplied.casefold()
    return [
        term
        for term in terms
        if term.casefold() in candidate_text.casefold()
        and term.casefold() not in folded
    ]


def check_edit(
    *, original: ContentVersion, candidate_html: str, fact_ids: tuple[str, ...],
    approved_facts: tuple[Fact, ...],
) -> VerificationDecision | None:
    """返回确定性的退回原因，通过时仍可继续语义核验。"""
    if not candidate_html.strip():
        return VerificationDecision(
            status="reject", reasons=("候选页面为空",)
        )
    if re.sub(r"\s+", "", candidate_html) == re.sub(
        r"\s+", "", original.html
    ):
        return VerificationDecision(
            status="reject", reasons=("候选页面没有产生实际变化",)
        )
    original_text = render_asset_text(original.html)
    candidate_text = render_asset_text(candidate_html)
    if not candidate_text.strip():
        return VerificationDecision(
            status="reject", reasons=("候选页面无法提取有效正文",)
        )
    if fact_ids and original_text == candidate_text:
        return VerificationDecision(status="reject", reasons=("事实编辑没有改变可见正文",))
    by_id = {f.fact_id: f for f in approved_facts}
    for fact_id in fact_ids:
        fact = by_id.get(fact_id)
        if (not fact or fact.entity_id != original.entity_id or fact.review_status != "approved"
                or fact.visibility != "public"):
            return VerificationDecision(status="reject", reasons=("工具引用未授权事实",))
        qualifiers = (fact.display_value, *fact.conditions, fact.applies_to_version or "")
        if any(re.sub(r"\s+", "", v) not in re.sub(r"\s+", "", candidate_text) for v in qualifiers):
            return VerificationDecision(status="reject", reasons=("候选稿缺少事实原值、单位或适用范围",))
    missing_links = sorted(_hrefs(original.html) - _hrefs(candidate_html))
    if missing_links:
        return VerificationDecision(
            status="reject",
            reasons=(
                "候选稿删除了原始页面链接：" + ", ".join(missing_links),
            ),
        )
    allowed_numbers = _numeric_tokens(original_text)
    for fact in approved_facts:
        allowed_numbers |= _numeric_tokens(fact.display_value)
        for condition in fact.conditions:
            allowed_numbers |= _numeric_tokens(condition)
    new_numbers = _numeric_tokens(candidate_text) - allowed_numbers
    if new_numbers:
        return VerificationDecision(
            status="reject",
            reasons=(
                "候选稿出现原文和批准事实中都不存在的数字："
                + ", ".join(sorted(new_numbers)),
            ),
        )
    allowed_number_units = _number_unit_tokens(original_text)
    for fact in approved_facts:
        allowed_number_units |= _number_unit_tokens(fact.display_value)
        for condition in fact.conditions:
            allowed_number_units |= _number_unit_tokens(condition)
    new_number_units = _number_unit_tokens(candidate_text) - allowed_number_units
    if new_number_units:
        return VerificationDecision(
            status="reject",
            reasons=(
                "候选稿出现原文和批准事实中都不存在的数字单位组合："
                + ", ".join(sorted(new_number_units)),
            ),
        )
    risky_claims = _new_page_terms(
        candidate_text,
        original_text,
        approved_facts,
        SENSITIVE_CLAIMS,
    )
    if risky_claims:
        return VerificationDecision(
            status="reject",
            reasons=(
                "候选稿新增了没有批准事实支持的声明："
                + ", ".join(risky_claims),
            ),
        )
    expanded_scope = _new_page_terms(
        candidate_text,
        original_text,
        approved_facts,
        UNIVERSAL_SCOPE_TERMS,
    )
    if expanded_scope:
        return VerificationDecision(
            status="reject",
            reasons=(
                "候选稿把适用范围扩大为原文和批准事实没有支持的范围："
                + ", ".join(expanded_scope),
            ),
        )
    return None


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


def _check_bindings(asset, accepted, eligible, facts, fact_ids, accepted_text, candidate_text):
    asset_id = asset.asset_id
    findings = []
    for fact in eligible.values():
        if fact.entity_id not in asset.subject_entity_ids and fact.fact_id not in fact_ids:
            continue
        before = bind_fact(accepted_text, fact, accepted.catalog, asset.subject_entity_ids)
        after = bind_fact(candidate_text, fact, accepted.catalog, asset.subject_entity_ids)
        supported = any(m.status == "support" for m in after)
        if not supported and any(m.status == "support" for m in before):
            findings.append(finding(
                "approved_fact_removed", "候选稿未保留原资产中同主体、同范围的批准事实。",
                asset_id=asset_id, fact_id=fact.fact_id,
            ))
        if fact.fact_id not in fact_ids:
            continue
        # 已有的竞品对照和其他版本说明可以保留，但不得将批准值新写给错误主体。
        added = (Counter((m.status, m.clause) for m in after)
                 - Counter((m.status, m.clause) for m in before))
        if any(status == "other_subject" for status, _ in added):
            findings.append(finding(
                "fact_subject_mismatch", "候选稿把批准事实写给了其他主体。",
                asset_id=asset_id, fact_id=fact.fact_id,
            ))
        # 已存在的其他版本说明可共存，新增说明必须另有同一范围的依据。
        unverified_scope = any(
            status == "other_scope" and not any(
                m.status == "support"
                for other in facts if other.entity_id == fact.entity_id
                and other.attribute == fact.attribute and other.fact_id != fact.fact_id
                for m in bind_fact(clause, other, accepted.catalog, asset.subject_entity_ids)
            )
            for status, clause in added
        )
        if (unverified_scope or any(status == "uncertain" for status, _ in added)
                or (not supported and any(m.status == "uncertain" for m in after))):
            findings.append(finding(
                "fact_binding_uncertain", "需复核同一断言的主体、属性、单位、条件和适用版本。",
                asset_id=asset_id, fact_id=fact.fact_id,
            ))
        elif not supported:
            findings.append(finding(
                "fact_value_missing", "未找到主体、适用范围和批准原值一致的断言。",
                asset_id=asset_id, fact_id=fact.fact_id,
            ))
    return findings


def _check_claims(asset_id, facts, accepted_text, candidate_text):
    findings = []
    allowed_text = accepted_text + "\n" + "\n".join(
        [
            "\n".join(
                [
                    fact.display_value,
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
            finding(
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
            finding(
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
            finding(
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
            finding(
                "expanded_scope",
                "候选稿扩大事实适用范围：" + ", ".join(expanded),
                asset_id=asset_id,
            )
        )
    return findings


def check_facts(
    task: EntityOptimizationTask, execution: EntityExecutionResult, candidate: KnowledgeSnapshot,
) -> list[GroupVerificationFinding]:
    """限定到原任务中的主体和公开事实，核对整篇变更稿。"""
    accepted = task.snapshot
    findings: list[GroupVerificationFinding] = []
    if candidate.catalog != accepted.catalog:
        findings.append(
            finding(
                "catalog_changed",
                "候选快照改变了实体目录或别名关系。",
            )
        )
    if candidate.facts != accepted.facts:
        findings.append(
            finding(
                "facts_changed",
                "候选快照改变了事实修订、证据或审核快照。",
            )
        )
    accepted_assets = {item.asset_id: item for item in accepted.assets}
    candidate_assets = {item.asset_id: item for item in candidate.assets}
    eligible = {item.fact_id: item for item in task.facts_for_generation()}
    actions = {a.action_id: a for a in execution.actions}
    patches_by_asset: dict[str, list] = {}
    for patch in execution.patch_records:
        patches_by_asset.setdefault(patch.asset_id, []).append(patch)
    changed_ids = set(patches_by_asset) | (candidate_assets.keys() - accepted_assets.keys())
    for asset_id in sorted(changed_ids):
        asset = candidate_assets.get(asset_id)
        if asset is None:
            continue
        patches = patches_by_asset.get(asset_id, [])
        fact_ids = sorted(
            {fid for patch in patches for fid in patch.fact_ids}
        )
        if not fact_ids:
            findings.append(
                finding(
                    "missing_fact_basis",
                    "候选修改没有关联批准事实依据。",
                    asset_id=asset_id,
                )
            )
        for fact_id in fact_ids:
            fact = eligible.get(fact_id)
            if fact is None:
                findings.append(
                    finding(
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
                    finding(
                        "fact_subject_mismatch",
                        "事实主体与目标资产的主体范围不一致。",
                        asset_id=asset_id,
                        fact_id=fact_id,
                    )
                )
        # 每个工具只对自己收到的基版负责，不能用相邻行动中获准的改动解释本次变化。
        original = accepted_assets.get(asset_id)
        before = original.active_version.content if original else ""
        versions = {v.version_id: v for v in asset.versions}
        for patch in patches:
            version = versions.get(patch.new_version_id)
            if version is None:
                continue  # 版本链检查会拒绝丢失的版本。
            current = asset.model_copy(update={"active_version_id": version.version_id})
            action = actions.get(patch.action_id)
            if (action and action.edit_tool and action.edit_tool != "evidence_linking"
                    and _hrefs(version.content) - _hrefs(before)):
                findings.append(finding("unapproved_link", "新增公开链接须使用已授权的证据关联工具。",
                                        asset_id=asset_id))
            findings.extend(check_fact_table(current, before, [patch], eligible, accepted.catalog))
            findings.extend(check_evidence_links(task, candidate, patch, before, version.content, eligible))
            if patch.generator_version != FACT_TABLE_VERSION:
                facts = [eligible[fid] for fid in patch.fact_ids if fid in eligible]
                if action:
                    findings.extend(check_structure(task, action, patch, before, version.content, facts))
                old = render_asset_text(before) if before else ""
                new = render_asset_text(version.content)
                if not new:
                    findings.append(finding("empty_candidate_asset", "候选资产无法提取有效正文。",
                                            asset_id=asset_id))
                elif old == new and action and action.edit_tool in {None, "fact_correction", "approved_fact_insertion"}:
                    findings.append(finding("no_visible_fact_change", "事实编辑没有改变可见正文。",
                                            asset_id=asset_id))
                findings.extend(_check_bindings(asset, accepted, eligible, facts, patch.fact_ids, old, new))
                findings.extend(_check_claims(asset_id, facts, old, new))
            before = version.content
    return findings
