"""核对变更组内外的来源是否存在冲突。"""
from __future__ import annotations

from agentgeo.knowledge import EntityOptimizationTask, KnowledgeSnapshot
from agentgeo.measurement import RetrievalConfig, build_frozen_corpus
from agentgeo.measurement.evidence.fact_binding import bind_fact, numeric_disagreements

from .contracts import GroupVerificationFinding, finding
from .fact_checks import UNIVERSAL_SCOPE_TERMS


def _supported_by_peer(match, fact, eligible, catalog, subjects, *, broad):
    """只用本句中的批准事实区分属性与版本，不能借用相邻句的条件。"""
    for peer in eligible:
        if peer.entity_id != fact.entity_id or peer.fact_id == fact.fact_id:
            continue
        if peer.attribute == fact.attribute:
            if broad and (peer.conditions or peer.applies_to_version):
                continue
        else:
            # 服务期限和交付时长可能同为 30 天。仅在明确指向另一属性时排除误匹配。
            if (match.status != "uncertain" or not (fact.unit or fact.display_value[0].isdigit())
                    or fact.attribute in match.clause or peer.attribute not in match.clause
                    or peer.display_value != fact.display_value):
                continue
        if any(m.status == "support" for m in bind_fact(match.clause, peer, catalog, subjects)):
            return True
    return False


def check_consistency(
    task: EntityOptimizationTask, candidate: KnowledgeSnapshot, config: RetrievalConfig,
) -> list[GroupVerificationFinding]:
    """对所有公开正文做跨来源检查，保留否定句的主体和版本限定。"""
    accepted = task.snapshot
    findings = []
    candidate_assets = {item.asset_id: item for item in candidate.assets}
    eligible = task.facts_for_generation()
    candidate_corpus = build_frozen_corpus(
        snapshot=candidate,
        as_of=task.as_of,
        config=config,
    )
    for document in candidate_corpus.documents:
        subjects = candidate_assets[document.asset_id].subject_entity_ids
        for fact in eligible:
            if fact.entity_id not in subjects:
                continue
            matches = bind_fact(document.text, fact, accepted.catalog, subjects)
            numbers = numeric_disagreements(document.text, fact, accepted.catalog, subjects)
            for match in (*matches, *numbers):
                if match.status in {"other_subject", "other_scope"}:
                    continue
                scoped = bool(fact.conditions or fact.applies_to_version)
                broad = scoped and any(term in match.clause for term in UNIVERSAL_SCOPE_TERMS)
                if not match.incomplete_context and (broad or match.status == "uncertain") and _supported_by_peer(
                    match, fact, eligible, accepted.catalog, subjects, broad=broad,
                ):
                    continue
                if match.status == "conflict":
                    findings.append(finding(
                        "cross_source_conflict", "同一主体及适用范围仍有与批准事实相反的表述。",
                        asset_id=document.asset_id, fact_id=fact.fact_id,
                    ))
                elif broad:
                    findings.append(finding(
                        "expanded_scope", "公开资料仍将有限条件的事实扩展到全部适用范围。",
                        asset_id=document.asset_id, fact_id=fact.fact_id,
                    ))
                elif match.status == "uncertain" and (
                    match.incomplete_context or match.negated or scoped or match in numbers
                ):
                    findings.append(finding(
                        "fact_binding_uncertain", "原有表述的主体、数值或适用范围尚未核实。",
                        asset_id=document.asset_id, fact_id=fact.fact_id,
                    ))
    return findings
