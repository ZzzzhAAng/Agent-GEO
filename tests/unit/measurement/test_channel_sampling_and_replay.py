"""通用观测可脱离厂商客户端使用。回放比较完整响应与历史用量。"""
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock

from agentgeo.measurement.contracts import Citation, ObservationUsage, VisibilitySample, raw_response_sha256
from agentgeo.measurement.sampling import validate_visibility
from agentgeo.providers import (
    ArkAdapter, ArkCitation, ArkClient, ArkTransportError, ArkUsage, ChannelAdapter, ObservationContext, reparse_ark,
)

from tests.fixtures.entities import NOW
from tests.fixtures.projects import ProductFixture


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.context = ObservationContext(
            sample_id="sample", task_id="task", run_id="round", query_id="q", query_text="如何选型？",
            intent="discovery", split="development", provider="ark", requested_model="m", received_at=NOW,
            raw_ref="archive/response.json", request_id="req", estimated_cost_cny="0.13",
        )
        self.raw = {
            "id": "resp", "model": "m", "status": "completed", "request_id": "req",
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "草稿"}]},
                {"type": "web_search_call", "action": {"query": "产品"}},
                {"type": "message", "content": [
                    {"type": "output_text", "text": "  推荐"},
                    {"type": "output_text", "text": "甲产品。", "annotations": [
                        {"type": "url_citation", "start_index": 0, "end_index": 3, "url": "https://a.invalid"},
                    ]},
                ]},
            ],
            "usage": {"input_tokens": 21, "output_tokens": 12, "total_tokens": 33,
                      "tool_usage": {"web_search": 2}},
        }

    def test_generic_measurement_imports_without_provider(self):
        subprocess.run([sys.executable, "-c", """
import sys
from agentgeo.measurement import VisibilitySample, validate_visibility
from agentgeo.orchestration import EnterpriseMasterAgent
assert 'agentgeo.providers.ark' not in sys.modules
assert 'Ark' not in str(VisibilitySample.model_json_schema())
assert not hasattr(VisibilitySample, 'reparse_ark')
"""], check=True)

    def test_raw_replay_preserves_offsets_usage_and_identity(self):
        row = ArkAdapter().normalize(self.raw, context=self.context)
        self.assertIs(type(row), VisibilitySample)
        self.assertIs(ArkCitation, Citation)
        self.assertIs(ArkUsage, ObservationUsage)
        self.assertEqual(row.answer, "推荐甲产品。")
        self.assertEqual(row.citations, (Citation(url="https://a.invalid", start_index=2, end_index=5),))
        self.assertEqual(row.search_queries, ("产品",))
        self.assertEqual(row.usage.web_search_requests, 2)
        self.assertEqual(row.usage.total_tokens, 33)
        self.assertEqual(row.raw_sha256, raw_response_sha256(self.raw))
        saved = row.model_dump_json()
        old = VisibilitySample.model_validate_json(saved)
        self.assertEqual(reparse_ark(old, self.raw).model_dump_json(), saved)
        self.assertEqual(old.model_dump_json(), saved)
        with self.assertRaisesRegex(ValueError, "指纹"):
            reparse_ark(old, {**self.raw, "usage": {}})

    def test_normalize_rejects_unrelated_or_incomplete_responses(self):
        for change in ({"model": "other"}, {"request_id": "other"}, {"status": "incomplete"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ArkAdapter().normalize({**self.raw, **change}, context=self.context)
        with self.assertRaisesRegex(ValueError, "指纹"):
            ArkAdapter().normalize(self.raw, context=self.context.model_copy(update={"raw_sha256": "0"*64}))

    def test_probe_is_explicit_and_never_generates_answers(self):
        client = Mock(spec=ArkClient)
        client.model_ids.return_value = ["m"]
        adapter = ArkAdapter(client)
        self.assertIsInstance(adapter, ChannelAdapter)
        self.assertEqual(adapter.capabilities.provider, "ark")
        self.assertEqual(adapter.probe(model="m").availability, "available")
        self.assertEqual(adapter.probe(model="other").availability, "unavailable")
        client.model_ids.side_effect = ArkTransportError()
        self.assertEqual(adapter.probe(model="m").availability, "unknown")
        client.create_response.assert_not_called()


class GenericSamplingTests(ProductFixture, unittest.TestCase):
    def test_another_channel_shares_accounting_and_scoring(self):
        intake = self.intake()
        plan, scope = intake.build()
        frozen = [s.model_dump_json() for s in self.natural_samples(intake) if s.split == "development"]
        rows = tuple(VisibilitySample.model_validate_json(s) for s in frozen)
        self.assertTrue(all(json.loads(s)["provider"] == "mock" for s in frozen))
        self.assertEqual([s.model_dump_json() for s in rows], frozen)
        bill = validate_visibility(rows, plan=plan, task_id=intake.task_id, run_id=scope.run_id,
                                   repeats=1, require_cost=False, sampling=scope.sampling)
        self.assertEqual(bill.usage.total_tokens, 25 * len(rows))
        self.assertEqual(bill.usage.web_searches, len(rows))
        scores = scope.quality(tuple(s.as_observation() for s in rows), plan.metrics)
        self.assertEqual(scores["metrics"]["target_mention"]["value"], 0)
