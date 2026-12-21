"""内容诊断子 Agent。"""
from __future__ import annotations

import json

from pydantic import ValidationError

from geo_platform.core import ContentVersion, Fact, QueryItem, SampleStatus
from geo_platform.llm import BudgetTracker, ChatModel
from geo_platform.measurement.evidence_parsing import ParsedEvidence

from .base import AgentOutputError, invoke_json
from .contracts import AssessmentOutcome, DiagnosisDecision


SYSTEM_PROMPT = """你是企业 GEO 的内容诊断子 Agent。

你只根据用户消息中的用户问题、基线回答、目标页面、已批准事实和可用工具做判断。
不得使用外部知识，不得编造企业事实，也不得假设未提供的数据存在。

只输出一个 JSON 对象，字段：
{
  "action": "edit | no_change | needs_evidence",
  "root_cause": "主要问题类型，例如 MISSING_INFO、BURIED_ANSWER、STRUCTURAL_WEAKNESS、LOW_INFO_DENSITY、SEMANTIC_IRRELEVANCE、UNKNOWN",
  "explanation": "诊断说明",
  "key_deficiency": "最关键的内容不足",
  "evidence": "来自基线回答或目标页面的证据",
  "required_fact_ids": ["只能从已批准事实中选择"],
  "severity": "low | medium | high | critical"
}

决策规则：
1. baseline_cited 为 true 时返回 no_change。
2. 如果目标页面内容完整、结构清晰，且基线未引用不能归因于事实缺失、埋藏位置或结构问题，返回 no_change。
   如果全文含有相关事实，但事实位于长篇内容末尾、读者难以在前部找到，返回 edit，
   可使用 BURIED_ANSWER 或 SEMANTIC_IRRELEVANCE，并在 required_fact_ids 中列出可前置的批准事实。
3. 如果回答用户问题必须使用页面中没有、且批准事实中也没有的信息，返回 needs_evidence。
   此时 required_fact_ids 必须为空；不要建议新增未批准的产品能力、价格、资质或服务。
4. 只有在页面内容存在可用已批准事实修正的缺口时返回 edit。
   有事实缺口的 edit 必须把所需事实 ID 放入 required_fact_ids。
5. 你不能写最终替换文案，只能选择事实 ID；程序会从批准事实中解析原文。
6. 基线未引用目标不自动意味着页面有缺陷；诊断必须给出具体证据或缺口。
"""


def _fact_payload(facts: tuple[Fact, ...]) -> str:
    payload = [
        {
            "fact_id": fact.fact_id,
            "attribute": fact.attribute,
            "value": fact.value,
            "conditions": list(fact.conditions),
            "applies_to_version": fact.applies_to_version,
        }
        for fact in facts
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


class DiagnosisAgent:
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
        assessment = AssessmentOutcome(
            status=evidence.status,
            is_cited=evidence.is_cited,
            target_mentioned=evidence.target_mentioned,
            answer=evidence.answer_text,
        )
        return await self.diagnose(
            query=query,
            target=target,
            assessment=assessment,
            approved_facts=approved_facts,
            allowed_tools=allowed_tools,
        )

    async def diagnose(
        self,
        *,
        query: QueryItem,
        target: ContentVersion,
        assessment: AssessmentOutcome,
        approved_facts: tuple[Fact, ...],
        allowed_tools: frozenset[str],
    ) -> DiagnosisDecision:
        user_prompt = (
            f"用户问题：{query.text}\n\n"
            f"基线是否引用目标：{assessment.is_cited}\n"
            f"基线回答：{assessment.answer or '（无可判定回答）'}\n\n"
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
        return decision
