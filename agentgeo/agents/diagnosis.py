"""内容诊断子 Agent。"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from pydantic import ValidationError

from agentgeo.core import ContentVersion, Fact, QueryItem, SampleStatus
from agentgeo.core.protocols import active_page_tools
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.measurement.evidence.parsing import ParsedEvidence

from .base import AgentOutputError, check_page_facts, invoke_json
from .contracts import DiagnosisDecision

if TYPE_CHECKING:
    from agentgeo.page.contracts import AssessmentOutcome


SYSTEM_PROMPT = """你是企业 GEO 的内容诊断子 Agent。

你只根据用户消息中的用户问题、基线回答、目标页面、已批准事实和可用工具做判断。
不得使用外部知识，不得编造企业事实，也不得假设未提供的数据存在。

只输出一个 JSON 对象，字段：
{
  "action": "edit | no_change | needs_evidence",
  "root_cause": "主要问题类型，例如 MISSING_INFO、BURIED_ANSWER、STRUCTURAL_WEAKNESS、LOW_INFO_DENSITY、SEMANTIC_IRRELEVANCE、UNKNOWN",
  "explanation": "诊断说明",
  "key_deficiency": "用户需要确认的产品、属性、版本或条件，以及页面表达与需求的具体差距",
  "evidence": "来自基线回答或目标页面的证据",
  "required_fact_ids": ["只能从已批准事实中选择"],
  "severity": "low | medium | high | critical"
}

决策规则：
1. 先识别问题意图，核对主体、版本和限制条件。在 evidence 中指出原文依据。
2. 已引用、信息已清楚或只有关键词差异时返回 no_change。未引用本身不能证明页面有缺陷。
3. 页面缺事实用 MISSING_INFO，已有表述没有说明用户关心的适用范围用 SEMANTIC_IRRELEVANCE，
   完整答案埋在末尾用 BURIED_ANSWER。上述 edit 均须列出所需的批准事实 ID。
4. 需要澄清的内容没有批准依据时返回 needs_evidence，required_fact_ids 为空。
5. 只有标题、列表等排版问题且无需改动文字时用 STRUCTURAL_WEAKNESS，允许 edit，事实 ID 为空。
6. 只诊断缺口，不写替换文案，不围绕单个问法添加关键词或卖点。
"""


def _fact_payload(facts: tuple[Fact, ...]) -> str:
    payload = [
        {
            "fact_id": fact.fact_id,
            "attribute": fact.attribute,
            "value": fact.display_value,
            "conditions": list(fact.conditions),
            "applies_to_version": fact.applies_to_version,
        }
        for fact in facts
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


class DiagnosisAgent:
    @staticmethod
    def diagnose_entity(*, task, answers, relevant_fact_ids, target_entity_id=None, measurement_mode="sandbox"):
        """逐份原答诊断。引文是证据，不能替代对主体与事实的核对。"""
        from agentgeo.measurement import build_frozen_corpus, diagnose_answer, retrieve

        corpus = build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of)
        return tuple(
            diagnose_answer(
                task=task, answer=answer, corpus=corpus,
                retrieval=None if measurement_mode == "natural" else retrieve(corpus, answer.query_text),
                target_entity_id=target_entity_id, measurement_mode=measurement_mode,
                relevant_fact_ids=relevant_fact_ids[answer.query_id],
            )
            for answer in answers
        )

    def __init__(self, model: ChatModel, budget: BudgetTracker):
        self._model = model
        self._budget = budget

    async def diagnose_from_evidence(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        evidence: ParsedEvidence,
        approved_facts: tuple[Fact, ...],
        allowed_tools: frozenset[str],
    ) -> DiagnosisDecision:
        """总纲①接口：证据解析服务的输出 → 可验证假设。

        只接受有效回答的 ParsedEvidence；失败或无效回答由测量层标注，
        不进入诊断。
        """
        if evidence.status != SampleStatus.OK:
            raise AgentOutputError("没有有效回答证据，不能进入诊断")
        if evidence.query_id != query.query_id:
            raise ValueError("证据不属于当前问题")
        return await self.diagnose(
            query=query,
            target=target,
            assessment=evidence,
            approved_facts=approved_facts,
            allowed_tools=allowed_tools,
        )

    async def diagnose(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        assessment: AssessmentOutcome | ParsedEvidence,
        approved_facts: tuple[Fact, ...],
        allowed_tools: frozenset[str],
    ) -> DiagnosisDecision:
        allowed_tools = active_page_tools(allowed_tools)
        check_page_facts(target, approved_facts)
        answer = assessment.answer_text if isinstance(assessment, ParsedEvidence) else assessment.answer
        user_prompt = (
            f"用户问题：{query.text}\n\n"
            f"基线是否引用目标：{assessment.is_cited}\n"
            f"基线回答：{answer or '（无可判定回答）'}\n\n"
            f"目标页面 HTML：\n{target.html[:8000]}\n\n"
            f"已批准公开事实：\n{_fact_payload(approved_facts)}\n\n"
            f"本轮允许的工具：{', '.join(sorted(allowed_tools))}"
        )
        payload = await invoke_json(
            self._model,
            self._budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            decision = DiagnosisDecision.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("诊断结果字段不合规") from exc
        known_facts = {fact.fact_id for fact in approved_facts}
        unknown = set(decision.required_fact_ids) - known_facts
        if unknown:
            raise AgentOutputError(
                "诊断引用了不存在的批准事实：" + ", ".join(sorted(unknown))
            )
        if decision.action == "edit":
            if decision.root_cause == "STRUCTURAL_WEAKNESS":
                if decision.required_fact_ids:
                    raise AgentOutputError("纯排版诊断不能指定待写入事实")
            elif not decision.required_fact_ids:
                return decision.model_copy(update={"action": "needs_evidence"})
        return decision
