"""人工审核 gate：把 LLM 问集候选变成一份可编辑的审核队列，并在审核后校验/冻结。"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from .contracts import EntityProfile, QuestionCandidate, QuestionSetCandidate
from .question_generator import METRIC_ROLES
from .question_generator_llm import candidate_from_llm_payload, validate_llm_queries


def _review_item(q: QuestionCandidate) -> dict[str, Any]:
    return {
        "query_id": q.query_id,
        "original_text": q.text,
        "intent": q.intent,
        "split": q.split,
        "cluster_id": q.cluster_id,
        "metric_role": q.metric_role,
        "relevant_fact_ids": list(q.relevant_fact_ids),
        "rationale": q.notes,
        "review_decision": "pending",
        "reviewed_text": "",
        "edited_intent": "",
        "edited_split": "",
        "edited_relevant_fact_ids": None,
        "review_comment": "",
    }


def create_review_queue(
    candidate: QuestionSetCandidate,
    *,
    candidate_file: str = "",
    instructions: str | None = None,
) -> dict[str, Any]:
    return {
        "review_version": "entity-question-human-review-v1",
        "status": "pending_human_review",
        "candidate_question_set_version": candidate.question_set_version,
        "candidate_file": candidate_file,
        "reviewer": "",
        "reviewed_at": "",
        "instructions": instructions
        or (
            "逐条填写 review_decision：approve / edit / reject。"
            "edit 时填写 reviewed_text；可改 edited_intent / edited_split / "
            "edited_relevant_fact_ids（null=不改）。新增题目填 additions。"
            "填好 reviewer 与 reviewed_at 后运行 question_review apply。"
        ),
        "items": [_review_item(q) for q in candidate.queries],
        "additions": [],
    }


def write_review_queue(queue: dict[str, Any], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def _edited_fact_ids(item: dict[str, Any]) -> tuple[str, ...]:
    value = item.get("edited_relevant_fact_ids")
    if value is None:
        return tuple(item.get("relevant_fact_ids", []))
    if not isinstance(value, list):
        raise ValueError(f"{item.get('query_id')} 的 edited_relevant_fact_ids 必须为数组或 null")
    return tuple(value)


def apply_review_decisions(
    candidate: QuestionSetCandidate,
    queue: dict[str, Any],
    profile: EntityProfile,
) -> QuestionSetCandidate:
    """应用人工决定并验证后产出 approved candidate（不覆盖原候选）。"""
    if not str(queue.get("reviewer", "")).strip():
        raise ValueError("请填写审核人 reviewer 后再提交")
    if not str(queue.get("reviewed_at", "")).strip():
        raise ValueError("请填写 reviewed_at 后再提交")
    items_by_id = {item["query_id"]: item for item in queue.get("items", [])}
    if set(items_by_id) != {q.query_id for q in candidate.queries}:
        raise ValueError("审核队列的 query_id 与候选题集不一致")

    reviewed: list[dict[str, Any]] = []
    counts = Counter()
    for original in candidate.queries:
        item = items_by_id[original.query_id]
        decision = item.get("review_decision", "pending")
        if decision not in {"approve", "edit", "reject"}:
            raise ValueError(
                f"{original.query_id} 的 review_decision 仍为 {decision!r}；请逐条填写"
            )
        counts[decision] += 1
        if decision == "reject":
            continue
        text = original.text
        intent = original.intent
        split = original.split
        facts = original.relevant_fact_ids
        if decision == "edit":
            text = str(item.get("reviewed_text") or "").strip() or text
            intent = item.get("edited_intent") or intent
            split = item.get("edited_split") or split
            facts = _edited_fact_ids(item)
        reviewed.append(
            {
                "text": text,
                "intent": intent,
                "split": split,
                "cluster_key": original.cluster_id.removeprefix("llm_"),
                "relevant_fact_ids": list(facts),
                "rationale": item.get("review_comment") or original.notes,
                "_original_query_id": original.query_id,
            }
        )

    for index, addition in enumerate(queue.get("additions", []), start=1):
        if not isinstance(addition, dict):
            raise ValueError("additions 必须是对象数组")
        reviewed.append(
            {
                "text": str(addition.get("text") or "").strip(),
                "intent": addition.get("intent"),
                "split": addition.get("split"),
                "cluster_key": str(addition.get("cluster_key") or f"human_add_{index}"),
                "relevant_fact_ids": list(addition.get("relevant_fact_ids") or []),
                "rationale": str(addition.get("rationale") or "人工补充"),
                "_original_query_id": None,
            }
        )

    if len(reviewed) != 18:
        raise ValueError(
            f"人工审核后题数为 {len(reviewed)}，必须保持 QuerySet 大小 18；"
            "请拒掉/补充到 18 题"
        )

    # 用与 LLM 生成时相同的结构/品牌/事实校验；允许人工改变 intent/split 分布。
    validated = validate_llm_queries(
        {"queries": [
            {k: v for k, v in item.items() if not k.startswith("_")}
            for item in reviewed
        ]},
        profile,
        expected_distribution=dict(Counter(item["intent"] for item in reviewed)),
        expected_split_counts=dict(Counter(item["split"] for item in reviewed)),
    )

    final_queries: list[QuestionCandidate] = []
    for item, q in zip(reviewed, validated):
        original_id = item.get("_original_query_id")
        if original_id:
            q = q.model_copy(update={"query_id": original_id})
        else:
            q = q.model_copy(
                update={"query_id": f"human_add_{sum(1 for x in final_queries if x.query_id.startswith('human_add_')) + 1:02d}"}
            )
        final_queries.append(q)

    result = QuestionSetCandidate(
        question_set_version=f"{candidate.question_set_version}-human-approved-v1",
        status="approved_by_human_review",
        entity_id=candidate.entity_id,
        created_at=candidate.created_at,
        design_basis=candidate.design_basis,
        target_platforms=candidate.target_platforms,
        n=len(final_queries),
        intent_counts=dict(Counter(q.intent for q in final_queries)),
        split_counts=dict(Counter(q.split for q in final_queries)),
        metric_roles=METRIC_ROLES,
        queries=tuple(final_queries),
        checks={
            **candidate.checks,
            "human_reviewed": True,
            "reviewer": queue.get("reviewer", ""),
            "reviewed_at": queue.get("reviewed_at", ""),
            "review_decisions": dict(counts),
            "additions": len(queue.get("additions", [])),
        },
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    candidate = QuestionSetCandidate.model_validate(
        json.loads(args.candidate.read_text(encoding="utf-8"))
    )
    queue = json.loads(args.queue.read_text(encoding="utf-8"))
    profile = EntityProfile.model_validate(json.loads(args.profile.read_text(encoding="utf-8")))
    result = apply_review_decisions(candidate, queue, profile)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(args.out), "status": result.status, "n": result.n}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
