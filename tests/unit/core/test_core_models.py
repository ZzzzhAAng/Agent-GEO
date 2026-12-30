from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime

from pydantic import ValidationError

from agentgeo.core import (
    ALLOWED_TOOLS,
    BASELINE_METRICS,
    BudgetLimits,
    ContentVersion,
    FactReviewStatus,
    FactVisibility,
    ModelConfigRefs,
    OptimizationTask,
    PROTOCOL_VERSION,
    QueryItem,
    SampleStatus,
    SourceAssignment,
    TokenUsage,
    sha256_text,
)

from tests.fixtures.assets import make_snapshot, make_version
from tests.fixtures.entities import PAGE_TIME as NOW, make_fact
from tests.fixtures.samples import make_sample


def make_refs(**overrides) -> ModelConfigRefs:
    values = {
        "master": "geo-master",
        "assessment": "geo-assessment",
        "diagnosis": "geo-diagnosis",
        "optimization": "geo-optimization",
        "verification": "geo-verification",
    }
    values.update(overrides)
    return ModelConfigRefs(**values)


def make_task(**overrides) -> OptimizationTask:
    values = {
        "task_id": "task-001",
        "entity_id": "yunheng",
        "original_version": make_version(),
        "competitors": (make_snapshot(),),
        "queries": (QueryItem(query_id="q1", text="是否支持私有化部署？"),),
        "query_set_version": "qset-1",
        "approved_facts": (make_fact(),),
        "model_refs": make_refs(),
        "allowed_tools": frozenset({"entity_injection"}),
        "budget": BudgetLimits(
            max_rounds=3,
            max_tool_calls=6,
            max_model_calls=12,
            max_tokens=100_000,
        ),
    }
    values.update(overrides)
    return OptimizationTask(**values)


class ContentVersionTests(unittest.TestCase):
    def test_create_computes_hash_and_model_is_frozen(self):
        version = make_version()
        self.assertEqual(version.content_sha256, sha256_text(version.html))
        with self.assertRaises(ValidationError):
            version.version_number = 1

    def test_tampered_hash_and_naive_time_are_rejected(self):
        with self.assertRaisesRegex(ValidationError, "content_sha256"):
            ContentVersion(
                version_id="v0",
                entity_id="yunheng",
                version_number=0,
                html="<p>已改</p>",
                content_sha256="0" * 64,
                created_at=NOW,
            )
        with self.assertRaisesRegex(ValidationError, "时区"):
            make_version(created_at=datetime(2026, 12, 15, 4, 0))

    def test_create_hashes_html_after_contract_whitespace_trimming(self):
        version = make_version(html="\n  <p>带换行的页面</p>\n")
        self.assertEqual(version.html, "<p>带换行的页面</p>")
        self.assertEqual(version.content_sha256, sha256_text(version.html))


class FactTests(unittest.TestCase):
    def test_approved_fact_requires_reviewer_and_review_time(self):
        with self.assertRaisesRegex(ValidationError, "审核人"):
            make_fact(reviewed_by=None)
        with self.assertRaisesRegex(ValidationError, "审核人"):
            make_fact(reviewed_at=None)
        self.assertEqual(make_fact().review_status, FactReviewStatus.APPROVED)

    def test_fact_dates_conditions_and_duplicate_items_are_validated(self):
        with self.assertRaisesRegex(ValidationError, "effective_to"):
            make_fact(
                effective_from=date(2026, 12, 15),
                effective_to=date(2026, 12, 14),
            )
        with self.assertRaisesRegex(ValidationError, "重复"):
            make_fact(conditions=("企业版", "企业版"))
        with self.assertRaisesRegex(ValidationError, "空字符串"):
            make_fact(conditions=("",))

    def test_pending_or_internal_fact_is_supported_outside_task_context(self):
        fact = make_fact(
            review_status=FactReviewStatus.PENDING,
            visibility=FactVisibility.INTERNAL,
            reviewed_by=None,
            reviewed_at=None,
        )
        self.assertEqual(fact.visibility, FactVisibility.INTERNAL)


class OptimizationTaskTests(unittest.TestCase):
    def test_task_accepts_approved_public_fact_and_current_page_tools(self):
        task = make_task()
        self.assertEqual(task.protocol_version, PROTOCOL_VERSION)
        self.assertEqual(task.allowed_tools, frozenset({"entity_injection"}))
        self.assertIsInstance(task.allowed_tools, frozenset)
        self.assertEqual(ALLOWED_TOOLS, {"entity_injection", "bluf_optimization", "structure_optimization"})

    def test_task_can_request_evidence_without_any_facts(self):
        task = make_task(approved_facts=())
        self.assertEqual(task.approved_facts, ())

    def test_old_page_permissions_are_preserved_in_storage_and_narrowed_only_for_execution(self):
        retired = {"data_serialization", "intent_realignment"}
        task = make_task(protocol_version="m0.2-v1", allowed_tools=retired | {"entity_injection"})
        restored = OptimizationTask.model_validate_json(task.model_dump_json())
        self.assertEqual(restored.for_execution(), make_task())
        self.assertEqual(restored.protocol_version, "m0.2-v1")
        self.assertEqual(restored.allowed_tools, retired | {"entity_injection"})
        with self.assertRaisesRegex(PermissionError, "已退役"):
            make_task(protocol_version="m0.2-v1", allowed_tools=retired).for_execution()
        for name in retired:
            with self.subTest(name=name), self.assertRaisesRegex(ValidationError, "白名单"):
                make_task(allowed_tools={name})
        with self.assertRaisesRegex(ValidationError, "白名单"):
            make_task(protocol_version="m0.2-v1", allowed_tools={"fact_table"})

    def test_task_rejects_unapproved_internal_or_wrong_entity_facts(self):
        cases = [
            (
                "已批准",
                make_fact(
                    review_status=FactReviewStatus.PENDING,
                    reviewed_by=None,
                    reviewed_at=None,
                ),
            ),
            ("允许公开", make_fact(visibility=FactVisibility.INTERNAL)),
            ("entity_id", make_fact(entity_id="another-company")),
        ]
        for message, fact in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValidationError, message):
                    make_task(approved_facts=(fact,))

    def test_task_rejects_duplicate_or_unknown_inputs(self):
        version = make_version()
        with self.assertRaisesRegex(ValidationError, "entity_id"):
            make_task(original_version=make_version(entity_id="another-company"))
        with self.assertRaisesRegex(ValidationError, "重复 query_id"):
            make_task(
                queries=(
                    QueryItem(query_id="q1", text="问题一"),
                    QueryItem(query_id="q1", text="问题二"),
                )
            )
        with self.assertRaisesRegex(ValidationError, "重复 document_id"):
            make_task(competitors=(make_snapshot(), make_snapshot()))
        with self.assertRaisesRegex(ValidationError, "白名单"):
            make_task(allowed_tools=frozenset({"persuasive_rewriting"}))
        with self.assertRaisesRegex(ValidationError, "protocol_version"):
            make_task(
                original_version=make_version(),
                protocol_version="m0.2-v999",
            )
        with self.assertRaises(ValidationError):
            make_task(allowed_tools=frozenset())

    def test_task_and_model_refs_forbid_hidden_fields_and_secrets(self):
        with self.assertRaises(ValidationError):
            make_task(holdout_queries=("隐藏问题",))
        with self.assertRaises(ValidationError):
            make_task(gold_answer="标准答案")
        with self.assertRaises(ValidationError):
            make_task(api_key="sk-should-not-be-here")
        with self.assertRaisesRegex(ValidationError, "配置引用"):
            make_refs(assessment="sk-should-not-be-here")
        with self.assertRaisesRegex(ValidationError, "配置引用"):
            make_refs(diagnosis="https://example.invalid/v1")
        with self.assertRaises(ValidationError):
            ModelConfigRefs(
                assessment="a",
                diagnosis="b",
                optimization="c",
                verification="d",
                api_key="sk-nope",
            )

    def test_budget_and_protocol_limits(self):
        budget = BudgetLimits(
            max_rounds=3,
            max_tool_calls=6,
            max_model_calls=12,
            max_tokens=100_000,
            max_cost_cny="1.50",
        )
        self.assertEqual(str(budget.max_cost_cny), "1.50")
        with self.assertRaises(ValidationError):
            BudgetLimits(
                max_rounds=4,
                max_tool_calls=6,
                max_model_calls=12,
                max_tokens=100_000,
            )
        with self.assertRaises(ValidationError):
            BudgetLimits(
                max_rounds=3,
                max_tool_calls=7,
                max_model_calls=12,
                max_tokens=100_000,
            )


class MeasurementSampleTests(unittest.TestCase):
    def test_valid_sample_preserves_order_mapping_and_usage(self):
        sample = make_sample()
        self.assertEqual(sample.source_order, ("S1", "S2"))
        self.assertEqual(sample.source_map[1].document_id, "yunheng")
        self.assertEqual(sample.cited_labels, ("S2",))
        with self.assertRaises(ValidationError):
            sample.attempt = 2

    def test_invalid_mappings_and_citations_are_rejected(self):
        with self.assertRaisesRegex(ValidationError, "source_order"):
            make_sample(source_order=("S1", "S1"))
        with self.assertRaisesRegex(ValidationError, "覆盖同一组"):
            make_sample(
                source_map=(
                    SourceAssignment(label="S1", document_id="zhizao"),
                    SourceAssignment(label="S9", document_id="yunheng"),
                )
            )
        with self.assertRaisesRegex(ValidationError, "cited_labels"):
            make_sample(cited_labels=("S9",))
        with self.assertRaisesRegex(ValidationError, "不能重复"):
            make_sample(cited_labels=("S2", "S2"))

    def test_error_and_invalid_samples_are_not_counted_as_citations(self):
        invalid = make_sample(
            status=SampleStatus.INVALID_RESPONSE,
            answer="",
            cited_labels=(),
            error="回答不是合法 JSON",
        )
        self.assertEqual(invalid.status, SampleStatus.INVALID_RESPONSE)
        with self.assertRaisesRegex(ValidationError, "错误或无效样本不能计为引用"):
            make_sample(
                status=SampleStatus.ERROR,
                answer="",
                error="超时",
                cited_labels=("S2",),
            )
        with self.assertRaisesRegex(ValidationError, "记录错误原因"):
            make_sample(
                status=SampleStatus.INVALID_RESPONSE,
                answer="",
                error="",
            )
        with self.assertRaisesRegex(ValidationError, "必须包含答案"):
            make_sample(status=SampleStatus.OK, answer="")
        with self.assertRaisesRegex(ValidationError, "错误字段"):
            make_sample(status=SampleStatus.OK, error="错误")

    def test_usage_total_must_match_when_all_counts_exist(self):
        with self.assertRaisesRegex(ValidationError, "total_tokens"):
            TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=16)
        partial = TokenUsage(total_tokens=16)
        self.assertEqual(partial.total_tokens, 16)


class ProtocolTests(unittest.TestCase):
    def test_metric_definitions_and_allowlist_are_frozen(self):
        self.assertEqual(
            set(BASELINE_METRICS),
            {"citation_rate", "target_mentioned_rate", "valid_sample_rate"},
        )
        metric = BASELINE_METRICS["citation_rate"]
        self.assertEqual(metric.denominator, "valid_samples")
        self.assertEqual(metric.numerator, "target_cited_samples")
        with self.assertRaises(TypeError):
            BASELINE_METRICS["unexpected"] = metric
        with self.assertRaises(FrozenInstanceError):
            metric.denominator = "planned_samples"
        with self.assertRaises(AttributeError):
            ALLOWED_TOOLS.add("unexpected_tool")


if __name__ == "__main__":
    unittest.main()
