"""实体整组语义核验子 Agent：只核对已批准事实与候选语义。"""
from __future__ import annotations

import json

from pydantic import ValidationError

from agentgeo.core import VerificationDecision
from agentgeo.llm import BudgetLedger, BudgetTracker, ChatModel

from ..base import AgentOutputError, invoke_json


SYSTEM_PROMPT = """你是独立的企业实体信息核验子 Agent。

你只根据已接受资产、候选资产、执行行动和已批准公开事实进行语义核验，
不得使用外部知识，不得替候选补充资料。

重点检查：
1. 候选是否改变了价格、数字、单位、版本、部署限制、服务条件或适用范围。
2. 候选是否遗漏批准事实的限定词、适用版本或条件。
3. 候选是否与已批准事实矛盾，或把局部能力扩大为全部版本/全部客户。
4. 候选是否新增无依据的免费试用、认证、保证或绝对化声明。
5. 原始链接和原有批准事实是否仍被保留。
6. 无法判断时返回 review，不要勉强通过。
7. 只判断候选相对原资产的改动是否有批准依据；不要因为原资产本来没有列出
   全部批准事实而拒绝。
8. 不得把公司资质写成产品认证，不得跨产品借用事实或客户案例。
9. reasons 最多列出 3 条，每条不超过 80 个汉字，保持简洁。

只输出一个 JSON 对象：
{"status":"pass | reject | review","reasons":["具体原因"]}
"""


class ModelGroupSemanticVerifier:
    verifier_version = "entity-group-semantic-v1"

    def __init__(self, model: ChatModel):
        self._model = model

    @property
    def model_id(self) -> str | None:
        return getattr(self._model, "model", None)

    async def verify(
        self,
        *,
        task,
        accepted_snapshot,
        candidate_snapshot,
        execution,
        budget: BudgetTracker | BudgetLedger | None = None,
    ) -> VerificationDecision:
        touched_ids = {
            patch.asset_id for patch in execution.patch_records
        }
        if not touched_ids:
            return VerificationDecision(
                status="pass", reasons=("没有候选资产变更。",)
            )
        if accepted_snapshot != task.snapshot or candidate_snapshot != execution.candidate_snapshot:
            raise PermissionError("语义核验输入与任务或候选不一致")
        task, execution = execution.model_inputs(task, self.model_id)
        accepted_snapshot = task.snapshot
        candidate_snapshot = execution.candidate_snapshot
        accepted_assets = {
            asset.asset_id: asset for asset in accepted_snapshot.assets
        }
        candidate_assets = {
            asset.asset_id: asset for asset in candidate_snapshot.assets
        }
        assets_payload = []
        for asset_id in sorted(touched_ids):
            before = accepted_assets.get(asset_id)
            after = candidate_assets.get(asset_id)
            assets_payload.append(
                {
                    "asset_id": asset_id,
                    "subject_entity_ids": after.subject_entity_ids if after else before.subject_entity_ids,
                    "title": after.title if after is not None else None,
                    "before_html": (
                        before.active_version.content if before is not None else ""
                    ),
                    "after_html": (
                        after.active_version.content if after is not None else ""
                    ),
                }
            )
        touched_subjects = {key for row in assets_payload for key in row["subject_entity_ids"]}
        facts_payload = [
            {
                "fact_id": fact.fact_id,
                "entity_id": fact.entity_id,
                "entity_name": accepted_snapshot.entity(fact.entity_id).canonical_name,
                "attribute": fact.attribute,
                "value": fact.display_value,
                "conditions": list(fact.conditions),
                "applies_to_version": fact.applies_to_version,
            }
            for fact in task.facts_for_generation() if fact.entity_id in touched_subjects
        ]
        actions_payload = [
            {
                "action_id": action.action_id,
                "action_type": action.action_type.value,
                "target_asset_id": action.target_asset_id,
                "fact_ids": list(action.fact_ids),
            }
            for action in execution.actions
            if action.status.value == "candidate_created"
        ]
        user_prompt = (
            f"任务：{task.task_id}\n"
            f"候选行动：{json.dumps(actions_payload, ensure_ascii=False)}\n\n"
            f"已批准公开事实：\n"
            f"{json.dumps(facts_payload, ensure_ascii=False, indent=2)}\n\n"
            f"发生变化的资产：\n"
            f"{json.dumps(assets_payload, ensure_ascii=False, indent=2)}"
        )
        payload = await invoke_json(
            self._model,
            budget,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        status = payload.get("status")
        if isinstance(status, str):
            normalized_status = status.strip().lower()
            status = {
                "approved": "pass",
                "passed": "pass",
                "ok": "pass",
                "rejected": "reject",
                "failed": "reject",
                "fail": "reject",
                "needs_review": "review",
                "pending": "review",
                "hold": "review",
            }.get(normalized_status, normalized_status)
            payload["status"] = status
        reasons = payload.get("reasons")
        if isinstance(reasons, str):
            reasons = [reasons]
            payload["reasons"] = reasons
        if isinstance(reasons, list):
            reasons = [
                str(item).strip()
                for item in reasons
                if str(item).strip()
            ]
            if not reasons and payload.get("status") == "pass":
                reasons = ["未发现需要拒绝或待审的变更。"]
            payload["reasons"] = reasons
        try:
            return VerificationDecision.model_validate(payload)
        except ValidationError as exc:
            raise AgentOutputError("整组语义核验结果字段不合规") from exc
