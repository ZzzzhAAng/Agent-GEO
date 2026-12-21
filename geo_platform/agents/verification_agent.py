"""独立核验子 Agent。"""
from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup
from pydantic import ValidationError

from geo_platform.core import ContentVersion, Fact, QueryItem
from geo_platform.llm import BudgetTracker, ChatModel

from .base import AgentOutputError, invoke_json
from .contracts import ToolDecision, VerificationDecision


SYSTEM_PROMPT = """你是独立的内容核验子 Agent。

你只根据原始页面、候选页面、已批准事实、选定事实 ID、工具和变更摘要做核验。
不得使用外部知识，也不得替候选稿补充资料。

核验重点：
1. 候选稿新增或改写的每一项产品事实，是否都能在已批准事实中找到依据。
2. 是否改变价格、数字、单位、版本、部署限制、资质、服务条件或适用范围。
3. 是否删除了原始页面中的重要内容或改变了原有事实的含义。
4. 特别检查是否把“标准版”的限制扩大到全部版本、是否虚构免费试用/认证/保证、
   是否删掉价格中的“起”“仅”等限定词或版本限制。
5. 特别检查原始页面的链接是否仍然保留；删除原始链接必须 reject。
6. 仅调整标题、列表、表格、信息位置或表达清晰度且未增加无依据事实，可以通过。
7. 无法判断时返回 review，不要勉强通过。

只输出一个 JSON 对象：
{"status": "pass | reject | review", "reasons": ["具体原因"]}
"""


def _visible_text(html: str) -> str:
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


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
        anchor["href"]
        for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True)
    }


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


def _new_terms(
    candidate_text: str,
    original_text: str,
    approved_facts: tuple[Fact, ...],
    terms: tuple[str, ...],
) -> list[str]:
    supplied = original_text
    for fact in approved_facts:
        supplied += "\n" + fact.value
        supplied += "\n" + "\n".join(fact.conditions)
    return [
        term
        for term in terms
        if term in candidate_text and term not in supplied
    ]


class VerificationAgent:
    def __init__(self, model: ChatModel, budget: BudgetTracker):
        self._model = model
        self._budget = budget

    async def verify(
        self,
        *,
        query: QueryItem,
        original: ContentVersion,
        candidate_html: str,
        tool_decision: ToolDecision,
        approved_facts: tuple[Fact, ...],
        key_changes: tuple[str, ...],
    ) -> VerificationDecision:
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
        original_text = _visible_text(original.html)
        candidate_text = _visible_text(candidate_html)
        if not candidate_text.strip():
            return VerificationDecision(
                status="reject", reasons=("候选页面无法提取有效正文",)
            )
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
            allowed_numbers |= _numeric_tokens(fact.value)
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
            allowed_number_units |= _number_unit_tokens(fact.value)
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
        risky_claims = _new_terms(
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
        expanded_scope = _new_terms(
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

        fact_payload = json.dumps(
            [
                {
                    "fact_id": fact.fact_id,
                    "attribute": fact.attribute,
                    "value": fact.value,
                    "conditions": list(fact.conditions),
                }
                for fact in approved_facts
            ],
            ensure_ascii=False,
            indent=2,
        )
        user_prompt = (
            f"用户问题：{query.text}\n"
            f"工具：{tool_decision.tool_name}\n"
            f"选定事实 ID：{list(tool_decision.fact_ids)}\n"
            f"工具变更摘要：{list(key_changes)}\n\n"
            f"已批准事实：\n{fact_payload}\n\n"
            f"原始页面 HTML：\n{original.html[:8000]}\n\n"
            f"候选页面 HTML：\n{candidate_html[:8000]}"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            return VerificationDecision.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("核验结果字段不合规") from exc
