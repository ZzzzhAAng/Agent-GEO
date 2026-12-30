"""单页结构消融。原稿和仅调整排版的候选独立评分，不走企业编辑、发布或真实渠道。"""
from __future__ import annotations

from typing import Self

from bs4 import BeautifulSoup
from pydantic import Field, model_validator

from agentgeo.agents import ActionPlan, OptimizationAgent
from agentgeo.core import BudgetLimits, ContentVersion, ContractModel, sha256_text
from agentgeo.llm import BudgetTracker
from agentgeo.llm.replay import Replay, ReplayModel
from agentgeo.measurement import RetrievalConfig, render_asset_text
from agentgeo.measurement.metrics.structure_study import StructureProbe, StudyQuery, score_structure


def _outside(html: str, target_id: str) -> str | None:
    page = BeautifulSoup(html, "html.parser")
    nodes = page.find_all(id=target_id)
    if len(nodes) != 1 or not render_asset_text(html, element_id=target_id):
        return None
    nodes[0].clear()
    return str(page)


class StructureStudy(ContractModel):
    original: ContentVersion
    target_element_id: str = Field(min_length=1)
    development: StudyQuery
    holdout: tuple[StructureProbe, ...] = Field(min_length=1)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    budget: BudgetLimits
    replay: Replay

    @model_validator(mode="after")
    def _validate(self) -> Self:
        self.replay.check_budget(self.budget)
        if _outside(self.original.html, self.target_element_id) is None:
            raise ValueError("需唯一定位有正文的目标区域")
        text = render_asset_text(self.original.html)
        questions = (self.development, *self.holdout)
        if (len({q.query_id for q in questions}) != len(questions)
                or len({q.text for q in questions}) != len(questions)
                or any(q.cluster_id == self.development.cluster_id for q in self.holdout)):
            raise ValueError("题目和 ID 不得重复，开发与留出语义簇必须互斥")
        for q in self.holdout:
            if text.count(q.expected_excerpt) != 1 or any(c in q.expected_excerpt for c in "。！？\n"):
                raise ValueError("评分依据须为原稿可见正文中唯一的单句摘录，不含句末标点")
        return self

    def fingerprint(self) -> str:
        return sha256_text(self.model_dump_json(round_trip=True))


async def _edit_twice(original, target_id, development, replay, tracker):
    agent = OptimizationAgent(ReplayModel(replay), tracker)
    plan = ActionPlan(
        plan_id="structure-only", query_id=development.query_id, selected_tool="structure_optimization",
        target_gap=f"只调整 id={target_id} 内部的标题和列表，保持文字和链接不变。{development.text}",
    )
    outside = _outside(original.html, target_id)
    candidate = None
    for _ in range(2):
        tracker.consume_round()
        tracker.consume_tool_call()
        try:
            attempt = await agent.generate_from_plan(
                action_plan=plan, query=development, current_version=candidate or original, approved_facts=(),
            )
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, ValueError):
                raise
            return candidate, "repeat_invalid_structure" if candidate else "invalid_structure"
        html = attempt.candidate_html
        if _outside(html, target_id) != outside:
            return candidate, "repeat_non_target_changed" if candidate else "non_target_changed"
        if candidate is not None:
            return candidate, None if html == candidate.html else "repeat_changed"
        candidate = ContentVersion.create(
            version_id=original.version_id + ":structure", entity_id=original.entity_id,
            version_number=original.version_number + 1, parent_version_id=original.version_id,
            html=html, created_at=original.created_at,
        )


async def run_structure_study(study: StructureStudy) -> dict:
    study = StructureStudy.model_validate(study.model_dump(round_trip=True))
    frozen = study.fingerprint()
    tracker = BudgetTracker(study.budget)
    candidate, issue = await _edit_twice(
        study.original, study.target_element_id, study.development, study.replay, tracker,
    )
    if frozen != study.fingerprint():
        raise ValueError("评分前冻结输入发生变化")
    usage = tracker.snapshot()
    baseline = score_structure(study.original, study.retrieval, study.holdout)
    edited = {
        "verification": "reject" if issue else "pass", "issue": issue,
        "repeat_identical": (issue is None) if candidate else None,
        "model_calls": usage.model_calls_used, "tool_calls": usage.tool_calls_used,
        "tokens": usage.tokens_used, "cost_cny": str(usage.cost_used_cny),
    }
    report = {
        "method": "offline-page-structure-v1", "input_sha256": frozen,
        "model": study.replay.model, "limits_per_arm": study.budget.model_dump(mode="json"),
        "arms": {
            "original": {**baseline, "tool_calls": 0, "model_calls": 0, "tokens": 0, "cost_cny": "0"},
            "structure_optimization": edited,
        },
    }
    if candidate is None:
        report["assessment"] = "invalid_candidate"
        return report
    edited.update(score_structure(candidate, study.retrieval, study.holdout))
    before, after = set(baseline["extracted_query_ids"]), set(edited["extracted_query_ids"])
    edited["improved_query_ids"] = sorted(after - before)
    edited["regressed_query_ids"] = sorted(before - after)
    edited["lost_retrieval_query_ids"] = sorted(set(baseline["retrieved_query_ids"]) - set(edited["retrieved_query_ids"]))
    edited["delta_pp"] = round(100 * (edited["macro_extraction_rate"] - baseline["macro_extraction_rate"]), 6)
    if issue:
        report["assessment"] = "invalid_candidate"
    elif edited["regressed_query_ids"] or edited["lost_retrieval_query_ids"] or edited["split_excerpt_query_ids"]:
        report["assessment"] = "regression"
    elif edited["improved_query_ids"]:
        report["assessment"] = "needs_replication"
    else:
        report["assessment"] = "no_gain"
    return report
