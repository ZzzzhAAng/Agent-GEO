"""回答观测：把原答解析为可回溯到原文位置的结构化断言。"""
from __future__ import annotations

import re
from enum import Enum
from typing import Self

from pydantic import ConfigDict, Field, computed_field, model_validator

from agentgeo.core import (
    ContractModel,
    SampleStatus,
    sha256_text,
)
from agentgeo.knowledge import EntityCatalog, EntityKind
from agentgeo.knowledge.resolution import assertion_subjects, product_versions, resolve_subject


class ClaimPolarity(str, Enum):
    AFFIRMED = "affirmed"
    NEGATED = "negated"
    UNCERTAIN = "uncertain"


class ClaimQuantifier(str, Enum):
    ALL = "all"
    SOME = "some"
    UNSPECIFIED = "unspecified"


class ClaimParseError(ValueError):
    """提取结果不能映射到原答位置或字段不合规。"""


class ObservedClaim(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    claim_id: str = Field(min_length=1)
    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    subject_text: str = Field(min_length=1)
    subject_entity_id: str | None = None
    subject_candidate_entity_ids: tuple[str, ...] = ()
    version_text: str | None = None
    version_entity_id: str | None = None
    version_candidate_entity_ids: tuple[str, ...] = ()
    attribute: str | None = None
    assertion: str = Field(min_length=1)
    polarity: ClaimPolarity
    quantifier: ClaimQuantifier = ClaimQuantifier.UNSPECIFIED
    conditions: tuple[str, ...] = ()
    quote: str = Field(min_length=1)
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    confidence: float = Field(ge=0, le=1)
    extractor_version: str = Field(min_length=1)
    cited_source_ids: tuple[str, ...] = ()
    requires_review: bool = False

    @model_validator(mode="after")
    def _validate_claim(self) -> Self:
        if self.end <= self.start:
            raise ValueError("断言结束位置必须晚于开始位置")
        if len(set(self.subject_candidate_entity_ids)) != len(
            self.subject_candidate_entity_ids
        ):
            raise ValueError("主体实体候选不能重复")
        if len(set(self.version_candidate_entity_ids)) != len(
            self.version_candidate_entity_ids
        ):
            raise ValueError("版本候选不能重复")
        if (
            self.subject_entity_id is not None
            and self.subject_candidate_entity_ids
            and self.subject_entity_id not in self.subject_candidate_entity_ids
        ):
            raise ValueError("主体实体 ID 必须在候选中")
        if (
            self.version_entity_id is not None
            and self.version_candidate_entity_ids
            and self.version_entity_id
            not in self.version_candidate_entity_ids
        ):
            raise ValueError("版本实体 ID 必须在候选中")
        if len(set(self.conditions)) != len(self.conditions):
            raise ValueError("断言条件不能重复")
        if any(not item.strip() for item in self.conditions):
            raise ValueError("断言条件不能为空")
        return self


def claim_is_grounded(claim: ObservedClaim, catalog: EntityCatalog) -> bool:
    """导入和模型抽取走同一检查，不能用另一条句子的主体或版本。"""
    key = claim.subject_entity_id
    if re.search(r"[。！？!?；;\n]", claim.quote.strip().rstrip("。！？!?；;")):
        return False
    if not key or assertion_subjects(claim.quote, catalog) != {key}:
        return False
    if resolve_subject(claim.subject_text, catalog) != {key}:
        return False
    versions = product_versions(claim.quote, catalog, key)
    if len(versions) > 1 or (versions and claim.version_entity_id not in versions):
        return False
    if claim.version_text and claim.version_text.casefold() not in claim.quote.casefold():
        return False
    if claim.version_entity_id:
        if not claim.version_text or not any(
            r.source_id == key and r.target_id == claim.version_entity_id and r.relation_type == "has_version"
            for r in catalog.relations
        ):
            return False
        if not catalog.entity(claim.version_entity_id).matches(claim.version_text):
            return False
    return all(value.casefold() in claim.quote.casefold() for value in claim.conditions)


class ObservedAnswer(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    answer_id: str = Field(min_length=1)
    query_id: str = Field(min_length=1)
    query_text: str = Field(min_length=1)
    answer_text: str = ""
    status: SampleStatus
    error: str = ""
    cited_source_ids: tuple[str, ...] = ()
    claims: tuple[ObservedClaim, ...] = ()
    extractor_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_answer(self) -> Self:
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

    @computed_field
    @property
    def requires_review(self) -> bool:
        return any(claim.requires_review for claim in self.claims)

    def claim(self, claim_id: str) -> ObservedClaim:
        try:
            return next(item for item in self.claims if item.claim_id == claim_id)
        except StopIteration:
            raise KeyError(f"未知断言：{claim_id}") from None


def parse_claim_extraction(
    payload: dict,
    *,
    answer_id: str,
    query_id: str,
    query_text: str,
    answer_text: str,
    status: SampleStatus,
    error: str = "",
    cited_source_ids: tuple[str, ...] = (),
    catalog: EntityCatalog,
    extractor_version: str = "structured-claim-json-v1",
    review_threshold: float = 0.75,
) -> ObservedAnswer:
    """校验模型输出的断言、引文、实体消歧和原答字符位置。"""
    if not 0 <= review_threshold <= 1:
        raise ValueError("审核置信度阈值必须在 [0,1]")
    if status != SampleStatus.OK:
        return ObservedAnswer(
            answer_id=answer_id,
            query_id=query_id,
            query_text=query_text,
            answer_text=answer_text,
            status=status,
            error=error or "测量状态无效",
            cited_source_ids=cited_source_ids,
            claims=(),
            extractor_version=extractor_version,
        )
    raw_claims = payload.get("claims")
    if not isinstance(raw_claims, list):
        raise ClaimParseError("提取结果必须包含 claims 数组")
    claims: list[ObservedClaim] = []
    for index, item in enumerate(raw_claims):
        if not isinstance(item, dict):
            raise ClaimParseError("每条断言必须是对象")
        try:
            subject_text = str(item["subject_text"]).strip()
            assertion = str(item["assertion"]).strip()
            quote = str(item["quote"])
            confidence = float(item["confidence"])
            polarity = ClaimPolarity(item["polarity"])
            quantifier = ClaimQuantifier(
                item.get("quantifier", ClaimQuantifier.UNSPECIFIED.value)
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ClaimParseError(f"断言 {index} 字段缺失或类型错误：{exc}") from exc
        if not subject_text or not assertion or not quote:
            raise ClaimParseError(f"断言 {index} 的字段不能为空")
        if not 0 <= confidence <= 1:
            raise ClaimParseError(f"断言 {index} 的置信度超出 [0,1]")
        positions: list[int] = []
        cursor = answer_text.find(quote)
        while cursor >= 0:
            positions.append(cursor)
            cursor = answer_text.find(quote, cursor + 1)
        if not positions:
            raise ClaimParseError(f"断言 {index} 的引文不在原答中")
        requested_start = item.get("quote_start")
        if requested_start is not None:
            try:
                requested = int(requested_start)
            except (TypeError, ValueError) as exc:
                raise ClaimParseError(f"断言 {index} 的 quote_start 无效") from exc
            if requested in positions:
                start = requested
            else:
                raise ClaimParseError(f"断言 {index} 的 quote_start 与引文不匹配")
        else:
            start = positions[0]
        end = start + len(quote)
        subject_ids = tuple(sorted(resolve_subject(subject_text, catalog)))
        version_text_raw = item.get("version_text")
        version_text = (
            str(version_text_raw).strip()
            if version_text_raw is not None and str(version_text_raw).strip()
            else None
        )
        if len(subject_ids) == 1 and not version_text:
            versions_in_quote = product_versions(quote, catalog, subject_ids[0])
            if len(versions_in_quote) == 1:
                version = catalog.entity(next(iter(versions_in_quote)))
                version_text = next((name for name in (version.canonical_name, *(a.text for a in version.aliases))
                                     if name.casefold() in quote.casefold()), None)
        versions = (
            catalog.resolve_alias(version_text, kind=EntityKind.VERSION)
            if version_text is not None
            else ()
        )
        version_ids = tuple(entity.entity_id for entity in versions)
        conditions_raw = item.get("conditions", [])
        if not isinstance(conditions_raw, list):
            raise ClaimParseError(f"断言 {index} 的 conditions 必须是数组")
        conditions = tuple(str(value).strip() for value in conditions_raw)
        requires_review = (
            confidence < review_threshold
            or len(subject_ids) != 1
            or len(versions) > 1
            or len(positions) > 1
            or (
                version_text is not None
                and not versions
                and quantifier != ClaimQuantifier.ALL
            )
        )
        claim_id = "claim-" + sha256_text(
            f"{answer_id}|{index}|{start}|{end}|{subject_text}|"
            f"{assertion}|{polarity.value}"
        )[:16]
        claims.append(
            ObservedClaim(
                claim_id=claim_id,
                answer_id=answer_id,
                query_id=query_id,
                subject_text=subject_text,
                subject_entity_id=subject_ids[0] if len(subject_ids) == 1 else None,
                subject_candidate_entity_ids=subject_ids,
                version_text=version_text,
                version_entity_id=version_ids[0] if len(version_ids) == 1 else None,
                version_candidate_entity_ids=version_ids,
                attribute=(
                    str(item["attribute"]).strip()
                    if item.get("attribute") is not None
                    and str(item["attribute"]).strip()
                    else None
                ),
                assertion=assertion,
                polarity=polarity,
                quantifier=quantifier,
                conditions=conditions,
                quote=quote,
                start=start,
                end=end,
                confidence=confidence,
                extractor_version=extractor_version,
                # 回答级来源无法证明单条断言。只有原始引用位置可用于绑定。
                cited_source_ids=(),
                requires_review=requires_review,
            )
        )
        if not claim_is_grounded(claims[-1], catalog):
            claims[-1] = claims[-1].model_copy(update={"requires_review": True})
    return ObservedAnswer(
        answer_id=answer_id,
        query_id=query_id,
        query_text=query_text,
        answer_text=answer_text,
        status=status,
        error=error,
        cited_source_ids=cited_source_ids,
        claims=tuple(claims),
        extractor_version=extractor_version,
    )
