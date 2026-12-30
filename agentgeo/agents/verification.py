"""独立核验角色。"""
from __future__ import annotations

import json

from pydantic import ValidationError

from .base import AgentOutputError, check_page_facts, invoke_json
from .contracts import ToolDecision
from agentgeo.core import ContentVersion, Fact, QueryItem, VerificationDecision
from agentgeo.llm import BudgetTracker, ChatModel
from agentgeo.optimization.verification.fact_checks import check_edit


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
6. 核对结构调整后版本、条件是否仍与对应结论处于同一段或同一列表项。拆散限制条件时退回。
7. 无法判断时返回 review，不要勉强通过。

只输出一个 JSON 对象：
{"status": "pass | reject | review", "reasons": ["具体原因"]}
"""


class VerificationAgent:
    async def verify_entity(self, *, task, execution):
        """草稿与补丁分别核验。未发送的纠错单不签发复测凭据。"""
        from agentgeo.optimization import EntityGroupVerifier
        from .adapters.group_verification import ModelGroupSemanticVerifier

        facts = {f.fact_id: f for f in task.facts_for_generation()}
        for ticket in execution.correction_tickets:
            asset = task.snapshot.asset(ticket.target_asset_id)
            expected = tuple(facts[key].statement() for key in ticket.fact_ids)
            if (not asset.public_readable or asset.control != "external_read_only" or ticket.fact_statements != expected
                    or any(facts[key].entity_id not in asset.subject_entity_ids for key in ticket.fact_ids)):
                raise ValueError("纠错草稿与来源或批准事实不一致")
        if not execution.verification_ready:
            return None
        semantic = ModelGroupSemanticVerifier(self._model) if self._model is not None else None
        return await EntityGroupVerifier(semantic_verifier=semantic).verify(
            task=task, execution=execution, budget=self._budget,
        )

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
        check_page_facts(original, approved_facts)
        rejection = check_edit(
            original=original, candidate_html=candidate_html,
            fact_ids=tool_decision.fact_ids, approved_facts=approved_facts,
        )
        if rejection is not None:
            return rejection

        fact_payload = json.dumps(
            [
                {
                    "fact_id": fact.fact_id,
                    "attribute": fact.attribute,
                    "value": fact.display_value,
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
