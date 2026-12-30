"""R3 无行动（观察）分支：证据不足或事实风险时选择暂不行动。

无行动路径不产生补丁、不送审、不发布，但同样可以进入复测（观察自然变化）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import Field

from agentgeo.core import ContractModel


class NoActionReason(str, Enum):
    NO_GAP = "no_gap"
    NO_CONTENT_CHANGE = "no_content_change"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    FACT_RISK = "fact_risk"


class NoActionRecord(ContractModel):
    record_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    action: Literal["observe"] = "observe"
    reason: NoActionReason
    reason_text: str = Field(min_length=1)
    evidence_refs: tuple[str, ...] = ()
    created_at: datetime
    retest_eligible: bool = True


def new_no_action_record(
    *,
    record_id: str,
    entity_id: str,
    query_id: str,
    reason: NoActionReason,
    reason_text: str,
    evidence_refs: tuple[str, ...] = (),
    now: datetime | None = None,
) -> NoActionRecord:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return NoActionRecord(
        record_id=record_id,
        entity_id=entity_id,
        query_id=query_id,
        reason=reason,
        reason_text=reason_text,
        evidence_refs=evidence_refs,
        created_at=value,
    )


def observation_retest_ready(record: NoActionRecord) -> bool:
    """无行动（observe）路径可以进入复测观察自然变化。"""
    return record.action == "observe" and record.retest_eligible
