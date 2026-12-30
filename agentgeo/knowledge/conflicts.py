"""同口径事实声明的数值、范围和时间冲突。"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Literal, Sequence

from pydantic import Field

from agentgeo.core import ContractModel

from .quantities import extract_quantities, extract_years, normalize_attribute, quantities_close


class FactClaim(ContractModel):
    claim_id: str = Field(min_length=1)
    attribute: str = Field(min_length=1)
    value: str = Field(min_length=1)
    source: str = ""
    source_type: Literal[
        "official", "media", "third_party", "internal", "old_website", "answer"
    ] = "third_party"
    as_of: date | None = None
    note: str = ""


class ConflictFinding(ContractModel):
    finding_id: str = Field(min_length=1)
    kind: Literal[
        "numeric_conflict",
        "scope_ambiguity",
        "timeline_conflict",
    ]
    severity: Literal["high", "medium", "low"]
    attribute: str = Field(min_length=1)
    claim_ids: tuple[str, ...] = Field(min_length=2)
    source_types: tuple[str, ...] = ()
    summary: str = Field(min_length=1)
    recommended_action: str = Field(min_length=1)


class FactConflictReport(ContractModel):
    report_version: str = "entity-fact-conflict-v1"
    claims_checked: int = Field(ge=0)
    findings: tuple[ConflictFinding, ...] = ()
    pending_confirmation: tuple[str, ...] = ()
    summary: str = ""


def _normalize_value(value: str) -> str:
    return re.sub(r"[\s，。；、,:：()（）]+", "", value).casefold()


def _source_types(group: Sequence[FactClaim]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.source_type for item in group))


def _severity(group: Sequence[FactClaim]) -> str:
    types = set(_source_types(group))
    if "old_website" in types:
        return "high"
    if "official" in types and (types - {"official"}):
        return "high"
    return "medium"


def _numeric_summary(items: list[tuple[str, str, float]]) -> str:
    return "；".join(f"{claim_id}={value:g}（{raw}）" for claim_id, raw, value in items)


def check_fact_conflicts(claims: Sequence[FactClaim]) -> FactConflictReport:
    """检查同一属性族的数值冲突、同值不同口径和时间线冲突。

    规则是保守的：只有同属性族且可解析数值时才判 numeric_conflict；
    同值但表述不同记为 scope_ambiguity；同属时间属性且年份不同记为
    timeline_conflict。全部结果都标为待确认，不自动裁决哪个为真。
    """
    sequence = tuple(claims)
    groups: dict[str, list[FactClaim]] = defaultdict(list)
    for claim in sequence:
        groups[normalize_attribute(claim.attribute)].append(claim)

    findings: list[ConflictFinding] = []
    counter = 0

    def add(kind: str, group: list[FactClaim], summary: str, action: str, severity="high") -> None:
        nonlocal counter
        counter += 1
        findings.append(
            ConflictFinding(
                finding_id=f"fc-{counter:03d}",
                kind=kind,
                severity=severity,
                attribute=group[0].attribute,
                claim_ids=tuple(item.claim_id for item in group),
                source_types=_source_types(group),
                summary=summary,
                recommended_action=action,
            )
        )

    for family, group in groups.items():
        if len(group) < 2:
            continue
        if family.endswith(("时间", "日期", "年份", "推出", "发布", "上市")):
            years_by_claim = {
                item.claim_id: extract_years(item.value) for item in group
            }
            years = sorted({y for values in years_by_claim.values() for y in values})
            if len(years) > 1:
                add(
                    "timeline_conflict",
                    group,
                    "时间线候选不一致："
                    + "；".join(f"{item.claim_id}={item.value}" for item in group),
                    "核对事件日期、版本与发布主体；确认前不得作为统一时间线引用。",
                )
            continue

        quantified = [(item, extract_quantities(item.value)) for item in group]
        with_quantity = [
            (item, quantities[0]) for item, quantities in quantified if quantities
        ]
        if not with_quantity:
            continue

        # 数值冲突：只保留第一条数量，避免把正文里的多个数字混在一起。
        distinct = []
        for item, quantity in with_quantity:
            distinct.append((item.claim_id, item.value, quantity.value))
        representatives: list[tuple[str, str, float]] = []
        for item, quantity in with_quantity:
            if not any(
                quantities_close(quantity.value, existing[2]) for existing in representatives
            ):
                representatives.append((item.claim_id, item.value, quantity.value))
        if len(representatives) > 1:
            add(
                "numeric_conflict",
                group,
                "同属性族数值不一致：" + _numeric_summary(distinct),
                "核对统计时间、口径和来源；确认前不得当作单一事实使用。",
            )

        # 同值异表述：提醒核验“口径是否相同”，不当作数量冲突。
        near_pairs: list[tuple[FactClaim, FactClaim]] = []
        for index, (left, left_q) in enumerate(with_quantity):
            for right, right_q in with_quantity[index + 1 :]:
                if (
                    quantities_close(left_q.value, right_q.value)
                    and _normalize_value(left.value) != _normalize_value(right.value)
                ):
                    near_pairs.append((left, right))
        if near_pairs:
            flat = list(dict.fromkeys([item for pair in near_pairs for item in pair]))
            add(
                "scope_ambiguity",
                flat,
                "数值相同但表述不同，需确认是否同一口径："
                + "；".join(f"{item.claim_id}={item.value}" for item in flat),
                "确认两个数值是否同一统计口径；确认前按‘待解释’处理。",
                severity="medium",
            )

    pending = tuple(
        f"请确认 {finding.finding_id}（{finding.attribute} / {finding.kind}）：{finding.summary}"
        for finding in findings
    )
    counts = {
        kind: sum(1 for finding in findings if finding.kind == kind)
        for kind in ("numeric_conflict", "scope_ambiguity", "timeline_conflict")
    }
    summary = (
        f"检查 {len(sequence)} 条 claim，发现 {len(findings)} 个待确认问题："
        f"numeric_conflict={counts['numeric_conflict']}，"
        f"scope_ambiguity={counts['scope_ambiguity']}，"
        f"timeline_conflict={counts['timeline_conflict']}。"
    )
    return FactConflictReport(
        claims_checked=len(sequence),
        findings=tuple(findings),
        pending_confirmation=pending,
        summary=summary,
    )
