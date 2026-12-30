"""回答观测子 Agent：只提取断言，不判断权威事实或改稿。"""
from __future__ import annotations

import json

from pydantic import ValidationError

from agentgeo.core import SampleStatus
from agentgeo.knowledge import EntityCatalog
from agentgeo.llm import BudgetLedger, BudgetTracker, ChatModel
from agentgeo.measurement.evidence.observation import (
    ClaimParseError,
    ObservedAnswer,
    parse_claim_extraction,
)

from ..base import AgentOutputError, invoke_json


EXTRACTOR_VERSION = "entity-claims-json-v1"

SYSTEM_PROMPT = """你是企业 GEO 的回答观测子 Agent。

你只从给定的用户问题、原答和引用来源列表中提取关于企业、品牌、产品和
版本的断言。不得引入外部知识，不得补充原答没有表达的断言，也不得判断
断言是否符合企业事实。事实核对与差距诊断由独立程序完成。

只输出一个 JSON 对象，字段：
{
  "claims": [
    {
      "subject_text": "原答中的企业、品牌、产品或版本主体名称",
      "version_text": "原答明确限定的版本名称；未明确时为 null",
      "attribute": "断言涉及的属性，例如部署方式、价格、操作权限",
      "assertion": "去掉否定词后的简洁肯定性断言内容",
      "polarity": "affirmed | negated | uncertain",
      "quantifier": "all | some | unspecified",
      "conditions": ["原答明确给出的限制条件"],
      "quote": "原答中逐字出现的支持该断言的完整短句",
      "quote_start": 0,
      "confidence": 0.0
    }
  ]
}

规则：
1. quote 必须是原答的逐字子串，quote_start 是该子串从 0 开始的字符位置；
   无法可靠定位的断言不要输出。
2. assertion 使用肯定性内容表达主体、属性和值，否定语义放在 polarity；
   例如原答“不支持私有化部署”应提取 assertion“支持私有化部署”、
   polarity“negated”。
3. 原答说“所有版本/均/都”时 quantifier 为 all；仅说某版本时 version_text
   写该版本。无法判断范围时用 unspecified，不要猜测。
4. conditions 只抄原答明确出现的条件，不补充原答未说的限制。
5. 无法确定主体、属性或断言时不要编造。置信度应反映原文是否明确，
   不反映你对外部事实的判断。
6. 原答没有值得保留的断言时返回 {"claims": []}。
"""


class ClaimObservationAgent:
    def __init__(
        self,
        model: ChatModel,
        budget: BudgetTracker | BudgetLedger | None = None,
        *,
        extractor_version: str = EXTRACTOR_VERSION,
        review_threshold: float = 0.75,
    ):
        self._model = model
        self._budget = budget
        self.extractor_version = extractor_version
        self.review_threshold = review_threshold
        if not 0 <= review_threshold <= 1:
            raise ValueError("审核置信度阈值必须在 [0,1]")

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
    ) -> ObservedAnswer:
        if status != SampleStatus.OK:
            return parse_claim_extraction(
                {"claims": []},
                answer_id=answer_id,
                query_id=query_id,
                query_text=query_text,
                answer_text=answer_text,
                status=status,
                error=error,
                cited_source_ids=cited_source_ids,
                catalog=catalog,
                extractor_version=self.extractor_version,
                review_threshold=self.review_threshold,
            )
        user_prompt = (
            f"用户问题：{query_text}\n\n"
            f"原答：\n{answer_text}\n\n"
            f"回答引用的来源 ID：{json.dumps(list(cited_source_ids), ensure_ascii=False)}"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            return parse_claim_extraction(
                payload,
                answer_id=answer_id,
                query_id=query_id,
                query_text=query_text,
                answer_text=answer_text,
                status=status,
                error=error,
                cited_source_ids=cited_source_ids,
                catalog=catalog,
                extractor_version=self.extractor_version,
                review_threshold=self.review_threshold,
            )
        except (ClaimParseError, ValidationError) as exc:
            raise AgentOutputError(f"回答断言解析失败：{exc}") from exc
