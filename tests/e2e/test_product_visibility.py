"""从产品建档到自然观测及后续批次。"""
from __future__ import annotations

import json
import unittest

from agentgeo import agents, projects
from agentgeo.orchestration import SamplingPlan

from tests.fixtures.assets import replace_text
from tests.fixtures.entities import EDITION, change
from tests.fixtures.models import Extractor
from tests.fixtures.projects import EndToEndFixture, measure_facts
from tests.fixtures.samples import claim, later


class ProductVisibility(EndToEndFixture, unittest.IsolatedAsyncioTestCase):
    async def test_version_baseline_and_independent_followup_at_exact_budget(self):
        i = self.intake()
        i = change(i, versions=[EDITION], budget=change(i.budget, max_model_calls=12, max_web_searches=12),
                   entity_budget=change(i.entity_budget, max_tokens=300))
        key, dev = self.begin(i, "建议选择甲产品企业版。")
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(doc.task.state, "observing")
        self.assertEqual(sum(row["mentions"] for row in json.loads(doc.artifacts["baseline"]).values()), 6)
        self.assertFalse(any(g["category"] == "product_not_mentioned"
                             for d in self.master.artifact(doc, "diagnoses") for g in d["gaps"]))
        self.reopen()
        followup = later(dev)
        # 改了采样时间和请求标识，仍然复用旧存档或旧响应。
        for reused in (dict(raw_ref=dev[0].raw_ref), dict(request_id=dev[0].response_id),
                       dict(raw_sha256=dev[0].raw_sha256)):
            with self.subTest(reused=reused), self.assertRaisesRegex(ValueError, "重复使用"):
                await self.master.observe_visibility(key, samples=[change(followup[0], **reused), *followup[1:]])
            self.assertEqual(self.service.load(key).task.usage.model_calls, 6)
        # 独立采集，回答正文可以完全相同。
        doc = await self.master.observe_visibility(key, samples=followup)
        self.assertEqual(doc.task.state, "reported")
        metrics = json.loads(doc.artifacts["natural_metrics"])
        for phase in ("baseline", "followup"):
            self.assertEqual(metrics[phase]["target_mention"]["value"], 1)
        self.assertEqual((doc.task.usage.model_calls, doc.task.usage.web_searches, doc.task.usage.total_tokens),
                         (12, 12, 300))

    async def test_invalid_proof_or_unsupported_goal_cannot_start_collection(self):
        i = self.intake()
        for quote in ("乙产品支持私有化部署", "甲产品不支持私有化部署"):
            page = replace_text(i.assets[0], "<p>"+quote+"。</p>")
            approval = change(i.approvals["f"], evidence=dict(
                quote=quote, locator="官网原句", asset_id=page.asset_id, asset_version_id=page.active_version_id))
            with self.subTest(quote=quote), self.assertRaisesRegex(ValueError, "证据"):
                self.master.create_product(change(i, assets=[page], approvals={"f": approval}), actor="项目")
        unsupported = change(i.metrics.primary_metric, metric_id="supported_recommendation", intent_scope=["selection"])
        with self.assertRaisesRegex(ValueError, "supported_recommendation"):
            self.master.create_product(change(i, metrics=change(i.metrics, primary_metric=unsupported)), actor="项目")
        # 同一任务 ID 仍可正常建档，证明前面没有持久化无效任务。
        key, dev = self.begin(i, "甲公司推荐兄弟产品。")
        doc = await self.master.prepare_visibility(key, samples=dev)
        self.assertEqual(json.loads(doc.artifacts["quality"])["metrics"]["target_mention"]["value"], 0)

    async def test_missing_primary_or_protection_denominator_blocks_report_after_restart(self):
        for guard in (False, True):
            i = measure_facts(change(self.intake(), task_id=f"metric-{guard}"), protection=guard)
            model = Extractor(claim()) if guard else Extractor()
            self.reopen({agents.AgentType.DIAGNOSIS: model})
            key, dev = self.begin(i, claim()["quote"])
            doc = await self.master.prepare_visibility(key, samples=dev)
            self.reopen({agents.AgentType.DIAGNOSIS: Extractor()})
            if guard:
                self.assertEqual(doc.task.state, "observing")
                doc = await self.master.observe_visibility(key, samples=later(dev))
            self.assertEqual(doc.task.state, "blocked")
            quality = json.loads(doc.artifacts["followup_quality" if guard else "quality"])
            self.assertEqual(quality["metrics"]["fact_error_rate"]["denominator"], 0)
            self.assertNotIn("natural_metrics", doc.artifacts)
            with self.assertRaises(projects.TaskTransitionError):
                await self.master.observe_visibility(key, samples=later(dev))

    async def test_budget_overrun_and_unknown_search_usage_isolated_on_disk(self):
        for missing in (False, True):
            i = self.intake()
            i = change(i, task_id=f"cost-{missing}", budget=change(
                i.budget, max_model_calls=50 if missing else 5, max_web_searches=0 if missing else 50))
            model = Extractor()
            self.reopen({agents.AgentType.DIAGNOSIS: model})
            key, dev = self.begin(i, "甲产品")
            if missing:
                dev = [change(s, web_search_items=0) for s in dev]
            await self.master.prepare_visibility(key, samples=dev)
            self.reopen()
            stored = self.service.load(key)
            self.assertEqual(stored.task.state, "budget_exhausted")
            self.assertEqual((stored.task.usage.model_calls, stored.task.usage.web_searches), (6, 6))
            if missing:
                self.assertIn("web_searches", stored.task.usage.incomplete_fields)
            raw = json.loads(stored.artifacts["restricted/audit/visibility_samples"])
            self.assertEqual([s["raw_sha256"] for s in raw], [s.raw_sha256 for s in dev])
            self.assertFalse({"answers", "baseline", "natural_metrics", "review_patch"} & stored.artifacts.keys())
            self.assertEqual(model.calls, 0)

    async def test_historical_response_cannot_be_used_for_formal_comparison(self):
        i = self.intake()
        key, dev = self.begin(i, "推荐甲产品。")
        def legacy(rows):
            return [change(s, channel_id=None, configuration_version=None, query_version=None, search_mode=None)
                    for s in rows]
        with self.assertRaises(ValueError):
            await self.master.prepare_visibility(key, samples=legacy(dev))
        self.assertEqual(self.service.load(key).task.usage.model_calls, 0)
        replay = change(i, task_id="archive", sampling=SamplingPlan(purpose="historical_replay"))
        key, dev = self.begin(replay, "推荐甲产品。")
        doc = await self.master.prepare_visibility(key, samples=legacy(dev))
        self.assertIn("historical_replay", doc.artifacts)
        self.assertNotIn("natural_metrics", doc.artifacts)
        self.reopen()
        with self.assertRaises(projects.TaskTransitionError):
            await self.master.observe_visibility(key, samples=later(dev))
