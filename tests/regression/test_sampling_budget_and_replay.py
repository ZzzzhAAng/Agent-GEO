"""采样预算、重复请求、正式批次与历史回放的边界。"""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from agentgeo import projects
from agentgeo.measurement.visibility import raw_response_sha256
from agentgeo.orchestration import SamplingPlan

from tests.fixtures.entities import NOW, change
from tests.fixtures.models import Extractor
from tests.fixtures.projects import ProductFixture
from tests.fixtures.samples import later


class SamplingBudgetTests(ProductFixture, unittest.IsolatedAsyncioTestCase):
    async def test_exact_budget_still_allows_local_statistics(self):
        i = self.intake()
        for limit in (6, 12):
            plan = change(i, task_id=f"exact-{limit}", budget=change(i.budget, max_model_calls=limit),
                          entity_budget=change(i.entity_budget, max_tokens=25*limit))
            key, dev = self.start_observation(plan)
            doc = await self.master.prepare_visibility(key, samples=dev)
            self.assertEqual(doc.task.state, "observing")
            self.assertEqual(doc.task.usage.model_calls, 6)
            self.assertIn("baseline", doc.artifacts)
            if limit == 12:
                obs = await self.master.observe_visibility(key, samples=later(dev))
                self.assertEqual(obs.task.state, "reported")
                self.assertEqual((obs.task.usage.model_calls, obs.task.usage.total_tokens), (12, 300))

    async def test_exact_budget_blocks_new_paid_extraction(self):
        i = self.intake()
        model = Extractor()
        key, dev = self.start_observation(change(i, budget=change(i.budget, max_model_calls=6)), model=model)
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual((doc.task.state, model.calls), ("budget_exhausted", 0))
        self.assertIn("visibility_samples", doc.artifacts)
        self.assertNotIn("baseline", doc.artifacts)

    async def test_over_budget_samples_are_auditable_but_isolated(self):
        i = self.intake()
        for index, plan in enumerate((change(i, budget=change(i.budget, max_model_calls=5)),
                                      change(i, entity_budget=change(i.entity_budget, max_tokens=149)))):
            key, dev = self.start_observation(change(plan, task_id=f"excess-{index}"))
            doc = await self.master.prepare_visibility(key, samples=dev)
            self.assertEqual(doc.task.state, "budget_exhausted")
            self.assertEqual(doc.task.usage.model_calls, 6)
            self.assertNotIn("visibility_samples", doc.artifacts)
            self.assertNotIn("answers", doc.artifacts)
            stored = self.service.load(key)
            self.assertEqual(len(json.loads(stored.artifacts["restricted/audit/visibility_samples"])), len(dev))
            with self.assertRaises(projects.TaskTransitionError):
                await self.master.prepare_visibility(key, samples=dev)
            self.assertEqual(self.service.load(key).task.usage.model_calls, 6)

    async def test_missing_search_count_has_lower_bound_and_requires_reconciliation(self):
        i = self.intake()
        key, dev = self.start_observation(change(i, budget=change(i.budget, max_web_searches=0)))
        doc = await self.master.prepare_visibility(key, samples=[change(s, web_search_items=0) for s in dev])
        self.assertEqual(doc.task.state, "budget_exhausted")
        self.assertEqual(doc.task.usage.web_searches, len(dev))
        self.assertIn("web_searches", doc.task.usage.incomplete_fields)
        note = json.loads(doc.artifacts["restricted/audit/visibility_samples_accounting"])
        self.assertEqual(note["unresolved"][dev[0].sample_id], ["web_searches"])

    async def test_unknown_usage_blocks_before_model_call(self):
        for field, update in (("tokens", {"usage": {}}), ("web_searches", {"web_search_items": 0}),
                              ("cost_cny", {})):
            i = self.intake()
            if field == "cost_cny":
                i = change(i, entity_budget=change(i.entity_budget, max_cost_cny="10"))
            model = Extractor()
            key, dev = self.start_observation(change(i, task_id=field), model=model)
            doc = await self.master.prepare_visibility(key, samples=[change(dev[0], **update), *dev[1:]])
            self.assertEqual((doc.task.state, model.calls), ("blocked", 0))
            self.assertNotIn("baseline", doc.artifacts)
            note = json.loads(doc.artifacts["visibility_samples_accounting"])
            self.assertIn(field, note["unresolved"][dev[0].sample_id])
            self.assertIn(field, doc.task.usage.incomplete_fields)
            self.assertEqual(doc.events[-1].action, "visibility_reconciliation_required")

    async def test_formal_sampling_requires_metadata_and_window(self):
        i = self.intake()
        with self.assertRaisesRegex(ValueError, "采样计划"):
            change(i, sampling=None).build()
        key, dev = self.start_observation(i)
        for field, value in (("channel_id", None), ("configuration_version", None), ("query_version", None),
                             ("search_mode", None), ("raw_ref", ""), ("raw_sha256", None),
                             ("batch_id", "followup"), ("received_at", i.sampling.baseline.ends_at)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                await self.master.prepare_visibility(key, samples=[change(dev[0], **{field: value}), *dev[1:]])
        self.assertEqual(self.service.load(key).task.usage.model_calls, 0)
        window = i.sampling.baseline
        with self.assertRaisesRegex(ValueError, "采样窗口"):
            change(i.sampling, followup=change(window, batch_id="next"))
        with self.assertRaisesRegex(ValueError, "批次"):
            change(i.sampling, followup=change(i.sampling.followup, batch_id=window.batch_id))

    async def test_independent_requests_with_equal_text_allowed_but_replay_rejected(self):
        key, dev = self.start_observation(self.intake())
        await self.master.prepare_visibility(key, samples=dev)
        follow = later(dev)
        switched = change(follow[0], response_id="", request_id="other")
        for reused in (change(switched, raw_ref=dev[0].raw_ref),
                       change(switched, raw_sha256=dev[0].raw_sha256),
                       change(switched, request_id=dev[0].response_id),
                       change(switched, raw_sha256=follow[1].raw_sha256)):
            with self.assertRaisesRegex(ValueError, "重复使用"):
                await self.master.observe_visibility(key, samples=[reused, *follow[1:]])
        self.assertEqual(self.service.load(key).task.usage.model_calls, len(dev))
        obs = await self.master.observe_visibility(key, samples=follow)
        self.assertEqual(obs.task.state, "reported")
        self.assertEqual(obs.task.usage.model_calls, 2*len(dev))
        self.assertEqual(obs.task.usage.incomplete_fields, ("cost_cny",))

    async def test_historical_replay_never_becomes_a_formal_batch(self):
        i = change(self.intake(), sampling=SamplingPlan(purpose="historical_replay"))
        with self.assertRaisesRegex(ValueError, "只读"):
            change(i, allowed_actions=["edit_existing_asset"]).build()
        key, dev = self.start_observation(i)
        legacy = [change(s, batch_id="", query_version=None, channel_id=None, configuration_version=None,
                         search_mode=None, raw_sha256=None, received_at=NOW-timedelta(days=90)) for s in dev]
        doc = await self.master.prepare_visibility(key, samples=legacy)
        self.assertEqual(doc.task.state, "reported")
        self.assertIn("historical_replay", doc.artifacts)
        self.assertNotIn("natural_metrics", doc.artifacts)
        self.assertEqual(json.loads(doc.artifacts["quality"])["purpose"], "historical_replay")
        with self.assertRaises(projects.TaskTransitionError):
            await self.master.observe_visibility(key, samples=later(dev))

    async def test_only_baseline_and_model_identity(self):
        i = self.intake()
        key, dev = self.start_observation(change(i, task_id="baseline", sampling=change(i.sampling, followup=None)))
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "reported")
        scores = json.loads(doc.artifacts["natural_metrics"])
        self.assertEqual(scores["purpose"], "formal")
        self.assertNotIn("followup", scores)
        model = Extractor()
        key, dev = self.start_observation(i, model=model)
        await self.master.prepare_visibility(key, samples=dev)
        model.model = "different"
        with self.assertRaisesRegex(ValueError, "模型"):
            await self.master.observe_visibility(key, samples=later(dev))
        model.model = "fixed"
        model.temperature = .7
        with self.assertRaisesRegex(ValueError, "模型"):
            await self.master.observe_visibility(key, samples=later(dev))
        self.assertEqual(self.service.load(key).task.usage.model_calls, 2*len(dev))

    def test_ark_reparse_checks_raw_digest(self):
        sample = self.natural_samples(self.intake())[0]
        raw = {"id": sample.response_id, "model": "fake", "status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "甲产品"}]}
        ]}
        parsed = change(sample, raw_sha256=None).reparse_ark(raw)
        self.assertEqual(parsed.raw_sha256, raw_response_sha256(raw))
        self.assertEqual(parsed.raw_sha256, raw_response_sha256(dict(reversed(list(raw.items())))))
        with self.assertRaisesRegex(ValueError, "指纹"):
            parsed.reparse_ark({**raw, "usage": {"total_tokens": 1}})
