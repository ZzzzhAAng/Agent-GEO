"""证据解析确定性服务（总纲第 3.3 节）。

把"是否引用/是否提及"的评估（AssessmentAgent）与"断言抽取"的观测
（ClaimObservationAgent）合成一个标准化的 ParsedEvidence，供诊断 Agent
使用。服务本身不调用模型、不改写原答，也不把搜索候选当作引用。

依赖方向：measurement 不导入 agents。两个协作者用 Protocol 描述，
由调用方注入具体实现。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from pydantic import Field, model_validator

from agentgeo.core import (
    CompetitorSnapshot,
    ContentVersion,
    ContractModel,
    MeasurementPhase,
    QueryItem,
    SampleStatus,
)
from agentgeo.knowledge import EntityCatalog

from .observation import ObservedAnswer, ObservedClaim

if TYPE_CHECKING:
    from agentgeo.page.contracts import AssessmentOutcome


class AssessmentLike(Protocol):
    """与 agentgeo.agents.AssessmentAgent 兼容的评估者。"""

    async def assess(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        competitors: tuple[CompetitorSnapshot, ...],
        phase: MeasurementPhase,
    ) -> "AssessmentOutcome": ...


class ClaimObservationLike(Protocol):
    """与 agentgeo.agents.ClaimObservationAgent 兼容的断言抽取者。"""

    extractor_version: str

    async def extract(
        self,
        *,
        answer_id: str,
        query_id: str,
        query_text: str,
        answer_text: str,
        status: SampleStatus,
        error: str = "",
        cited_source_ids: tuple[str, ...] = (),
        catalog: EntityCatalog,
    ) -> ObservedAnswer: ...


class ParsedEvidence(ContractModel):
    """单条回答槽位的标准化证据。

    引用与提及标记来自评估者；断言来自观测者；二者都以同一条原答为准。
    失败或无效回答不得计为引用，也不得产生可用于改稿的断言。
    """

    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    status: SampleStatus
    answer_text: str = ""
    error: str = ""
    is_cited: bool = False
    target_mentioned: bool = False
    claims: tuple[ObservedClaim, ...] = ()
    cited_source_ids: tuple[str, ...] = ()
    extractor_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_evidence(self) -> "ParsedEvidence":
        if len(set(self.cited_source_ids)) != len(self.cited_source_ids):
            raise ValueError("回答引用的来源 ID 不能重复")
        claim_ids = [claim.claim_id for claim in self.claims]
        if len(set(claim_ids)) != len(claim_ids):
            raise ValueError("断言 ID 不能重复")
        if self.status != SampleStatus.OK:
            if not self.error.strip():
                raise ValueError("错误或无效回答必须保留错误原因")
            if self.claims:
                raise ValueError("无效或错误回答不得产生可用于改稿的断言")
            if self.is_cited or self.target_mentioned:
                raise ValueError("失败或无效回答不能计为引用或提及")
            return self
        if not self.answer_text.strip():
            raise ValueError("有效回答不能为空")
        if self.error:
            raise ValueError("有效回答不能包含错误字段")
        for claim in self.claims:
            if claim.answer_id != self.answer_id or claim.query_id != self.query_id:
                raise ValueError("断言必须属于当前回答和问题")
            if claim.end > len(self.answer_text):
                raise ValueError("断言位置超出原答长度")
            if self.answer_text[claim.start : claim.end] != claim.quote:
                raise ValueError("断言原文片段与回答区间不一致")
        return self

    @property
    def requires_review(self) -> bool:
        return any(claim.requires_review for claim in self.claims)

    @property
    def review_claim_ids(self) -> tuple[str, ...]:
        return tuple(
            claim.claim_id for claim in self.claims if claim.requires_review
        )


class EvidenceParsingService:
    """证据解析服务：评估 + 断言抽取 → ParsedEvidence。

    服务只做编排与标准化，不自行判断事实真伪；无效回答直接返回
    失败证据，不调用评估者和观测者。
    """

    def __init__(
        self,
        assessment: AssessmentLike,
        observation: ClaimObservationLike,
    ):
        self._assessment = assessment
        self._observation = observation

    async def parse_evidence(
        self,
        *,
        answer_id: str,
        query: QueryItem,
        answer_text: str,
        status: SampleStatus,
        catalog: EntityCatalog,
        target: ContentVersion,
        competitors: tuple[CompetitorSnapshot, ...] = (),
        phase: MeasurementPhase = MeasurementPhase.BASELINE,
        error: str = "",
        cited_source_ids: tuple[str, ...] = (),
    ) -> ParsedEvidence:
        """解析一条回答槽位，返回可交给诊断 Agent 的标准化证据。"""
        common = dict(
            answer_id=answer_id,
            query_id=query.query_id,
            answer_text=answer_text,
            status=status,
            error=error,
            cited_source_ids=cited_source_ids,
            extractor_version=self._observation.extractor_version,
        )
        if status != SampleStatus.OK:
            return ParsedEvidence(**{**common, "error": error or "测量状态无效"})

        assessment = await self._assessment.assess(
            query=query,
            target=target,
            competitors=competitors,
            phase=phase,
        )
        if assessment.status != SampleStatus.OK:
            return ParsedEvidence(
                **{
                    **common,
                    "status": assessment.status,
                    "error": assessment.error or "评估状态无效",
                }
            )

        if assessment.answer != answer_text:
            raise ValueError("评估结果与待解析的原答不一致")
        observed = await self._observation.extract(
            answer_id=answer_id,
            query_id=query.query_id,
            query_text=query.text,
            answer_text=answer_text,
            status=status,
            error=error,
            cited_source_ids=cited_source_ids,
            catalog=catalog,
        )
        if (observed.answer_id != answer_id or observed.query_id != query.query_id
                or observed.query_text != query.text or observed.answer_text != answer_text or observed.status != status
                or observed.cited_source_ids != cited_source_ids):
            raise ValueError("断言抽取结果与原始样本不一致")
        return ParsedEvidence(
            answer_id=answer_id,
            query_id=query.query_id,
            status=status,
            answer_text=answer_text,
            is_cited=assessment.is_cited,
            target_mentioned=assessment.target_mentioned,
            claims=observed.claims,
            cited_source_ids=observed.cited_source_ids,
            extractor_version=observed.extractor_version,
        )
