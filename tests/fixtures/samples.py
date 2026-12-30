"""问题、断言、原答和独立后续批次。"""
from __future__ import annotations

from datetime import timedelta

from agentgeo import measurement
from agentgeo.core import (
    MeasurementPhase,
    MeasurementSample,
    QueryItem,
    SampleStatus,
    SourceAssignment,
    TokenUsage,
    sha256_text,
)

from tests.fixtures.entities import NOW, change


def make_sample(**overrides) -> MeasurementSample:
    values = {
        "run_id": "run-1",
        "group_id": "A",
        "phase": MeasurementPhase.BASELINE,
        "pair_id": "q1:r1",
        "request_id": "req-001",
        "attempt": 1,
        "query_id": "q1",
        "query_version": "qset-1",
        "source_order": ("S1", "S2"),
        "source_map": (
            SourceAssignment(label="S1", document_id="zhizao"),
            SourceAssignment(label="S2", document_id="yunheng"),
        ),
        "prompt_version": "fixed-sources-json-v2",
        "model_version": "deepseek-flash",
        "answer": "云衡ERP支持私有化部署。",
        "cited_labels": ("S2",),
        "status": SampleStatus.OK,
        "usage": TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    }
    values.update(overrides)
    return MeasurementSample(**values)


QUESTION = QueryItem(query_id="q1", text="有哪些支持私有化部署的ERP？")


def questions(first="有哪些国内ERP系统？"):
    templates = [
        ("discovery", 4, "有哪些制造业系统"),
        ("selection", 4, "采购系统如何选择"),
        ("fact", 7, "甲产品支持私有化部署吗"),
        ("comparison", 3, "甲产品与乙产品有什么区别"),
    ]
    rows = []
    for intent, count, subject in templates:
        for i in range(count):
            rows.append(dict(text=f"场景{i}下{subject}？", intent=intent,
                             split="development" if len(rows) < 12 else "hidden_validation",
                             cluster_key=f"{intent}-{i}", rationale="回归测试",
                             relevant_fact_ids=["f"] if intent == "fact" else []))
    rows[0]["text"] = first
    return {"queries": rows}


def baseline(polarity="negated", prefix="ans"):
    result = []
    for i in range(3):
        answer_id = f"{prefix}{i}"
        text = "甲产品不支持私有化部署" if polarity == "negated" else "甲产品支持私有化部署"
        result.append(measurement.ObservedAnswer(
            answer_id=answer_id, query_id=QUESTION.query_id, query_text=QUESTION.text,
            answer_text=text, extractor_version="fixture", status="ok", cited_source_ids=("product",),
            claims=[dict(
                claim_id=f"claim{i}", answer_id=answer_id, query_id=QUESTION.query_id,
                subject_text="甲产品", subject_entity_id="a", attribute="部署方式",
                assertion=text, polarity=polarity, quote=text, start=0, end=len(text),
                confidence=1, extractor_version="fixture", cited_source_ids=["product"],
            )] if polarity else [],
        ))
    return tuple(result)


def claim(subject="甲产品", *, negative=True, confidence=1):
    return dict(subject_text=subject, quote=subject + ("不" if negative else "") + "支持私有化部署",
                polarity="negated" if negative else "affirmed", attribute="部署方式",
                assertion="支持私有化部署", confidence=confidence)


def later(samples):
    return [change(s, sample_id="later-"+s.sample_id, response_id="later-"+s.response_id,
                   batch_id="followup", raw_ref="later/"+s.raw_ref, raw_sha256=sha256_text("later-"+s.sample_id),
                   received_at=NOW+timedelta(days=1)) for s in samples]


def scoped_denial(task):
    """核验测试用明确限定主体和版本的反例，避免在前置诊断中被拦截。"""
    fact = task.snapshot.facts[0].fact
    quote = "甲产品" + (fact.applies_to_version or "") + "".join(fact.conditions) + "不支持私有化部署"
    return tuple(change(a, answer_text=quote, claims=[
        change(a.claims[0], quote=quote, assertion=quote, end=len(quote))
    ]) for a in baseline())
