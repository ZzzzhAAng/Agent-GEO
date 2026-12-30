"""阶段间只依赖已保存的检查点，测试中断时的恢复边界。"""
import unittest
from unittest.mock import patch

from agentgeo import optimization, projects
from agentgeo.orchestration import EnterpriseMasterAgent
from agentgeo.orchestration.context import AgentType, artifact
from agentgeo.orchestration.sandbox import group_patch
from agentgeo.orchestration.workflows import baseline, intervention, review

from tests.fixtures.entities import change
from tests.fixtures.models import Extractor, Model
from tests.fixtures.projects import EndToEndFixture, ProductFixture, scope_for
from tests.fixtures.samples import baseline as answers, later, make_sample


class WorkflowTests(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.scope = scope_for(self.task, edit_tool="entity_injection")
        self.key = self.start(self.scope)
        ctx = self.master._context
        doc = baseline.record_answers(ctx, self.service.load(self.key), self.scope, answers(), None)
        self.doc = baseline.check_quality(ctx, doc, self.scope)

    def reopen(self, writer):
        return EnterpriseMasterAgent(
            self.service, approvers=frozenset({"审核"}), publishers=frozenset({"发布"}),
            models={AgentType.OPTIMIZATION: writer},
        )

    async def test_review_uses_shared_candidate_rules_without_starting_retest(self):
        master = self.reopen(Model("fixed"))
        with patch.object(optimization.EntityRetestRunner, "validate_admission",
                          side_effect=AssertionError("送审不应调用复测工作流")):
            doc = await master.prepare(self.key)
            self.assertEqual(doc.task.state, "reviewing")
            execution, verification, _, _ = review.restore(
                master._context, doc, self.scope, approved=False,
            )
            record, = execution.patch_records
            altered = change(execution, patch_records=[change(record, new_content_sha256="0" * 64)])
            with self.assertRaisesRegex(projects.ApprovalError, "哈希"):
                group_patch(self.scope, altered, verification)
            with self.assertRaisesRegex(projects.ApprovalError, "核验范围"):
                group_patch(self.scope, execution, change(verification, verified_asset_ids=("other",)))

    async def test_resume_after_rejection_only_runs_revision(self):
        first = Model("fixed", "<p>乙产品支持私有化部署。</p>")
        ctx = self.reopen(first)._context
        doc = await intervention.diagnose(ctx, self.doc, self.scope)
        doc = await intervention.plan_actions(ctx, doc, self.scope)
        doc = await intervention.generate(ctx, doc, self.scope, 1)
        rejected = await intervention.verify(ctx, doc, self.scope, 1)
        self.assertEqual(rejected.events[-1].action, "verification_rejected")
        self.assertEqual(rejected.task.usage.model_calls, 1)
        self.assertNotIn("approved_attempt", rejected.artifacts)

        self.service.pause(self.key, actor="项目")
        self.service.resume(self.key, actor="项目")
        writer = Model("fixed")
        master = self.reopen(writer)
        doc = await master.prepare(self.key)
        self.assertEqual(doc.task.state, "reviewing")
        self.assertEqual(doc.artifacts["approved_attempt"], "2")
        self.assertEqual(doc.task.usage, projects.BudgetUsage(
            rounds=2, tool_calls=2, model_calls=2, unclassified_tokens=60,
        ))
        self.assertEqual(await master.prepare(self.key), doc)
        self.assertEqual(len(writer.prompts), 1)
        self.assertIn("乙产品支持私有化部署", writer.prompts[0])
        self.assertIn("fact_subject_mismatch", writer.prompts[0])
        for key in ("execution", "verification"):
            self.assertEqual(artifact(doc, key), artifact(rejected, key))
        _, result, _, _ = review.restore(master._context, doc, self.scope, approved=False)
        self.assertEqual(result.status, "pass")
        self.assertEqual(artifact(doc, "verification", attempt=2)["verification_id"], result.verification_id)

    async def test_incomplete_dispatch_requires_reconciliation_before_retry(self):
        ctx = self.master._context
        doc = await intervention.diagnose(ctx, self.doc, self.scope)
        doc = await intervention.plan_actions(ctx, doc, self.scope)
        pending = ctx.start(doc, "optimization/1")
        writer = Model("fixed")
        with self.assertRaisesRegex(projects.TaskTransitionError, "核账"):
            await self.reopen(writer).prepare(self.key)
        self.assertFalse(writer.prompts)
        self.assertEqual(self.service.load(self.key), pending)


class ImportRecoveryTests(EndToEndFixture, unittest.IsolatedAsyncioTestCase):
    async def test_natural_imports_resume_without_replacing_samples_or_rebilling(self):
        key, rows = self.begin(self.intake(), "甲产品支持私有化部署。")
        with patch.object(baseline, "_extract", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            await self.master.prepare_visibility(key, samples=rows)
        stored = self.service.load(key)
        self.assertEqual(stored.task.state, "measuring")
        self.assertEqual(stored.task.usage.model_calls, len(rows))
        self.reopen({AgentType.DIAGNOSIS: Extractor()})
        with self.assertRaisesRegex(ValueError, "抽取方式"):
            await self.master.prepare(key)
        self.assertEqual(self.service.load(key), stored)
        self.reopen()
        observing = await self.master.prepare(key)
        self.assertEqual(observing.task.state, "observing")
        self.assertEqual(observing.task.usage, stored.task.usage)

        with patch.object(baseline, "_extract", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            await self.master.observe_visibility(key, samples=later(rows))
        pending = self.service.load(key)
        self.reopen()
        report = await self.master.prepare(key)
        self.assertEqual(report.task.state, "reported")
        self.assertEqual(report.task.usage, pending.task.usage)
        self.assertEqual(report.task.usage.model_calls, 2 * len(rows))
        self.assertEqual(report.artifacts["visibility_followup"], pending.artifacts["visibility_followup"])

    async def test_sandbox_import_reuses_paid_samples_and_only_bills_extraction(self):
        key = self.start(scope_for(self.task))
        text = "甲产品不支持私有化部署"
        rows = [make_sample(run_id="run", query_version="q-v1", model_version="fake",
                            request_id=f"req-{i}", pair_id=f"pair-{i}", answer=text) for i in range(3)]
        usage = projects.BudgetUsage(model_calls=3, prompt_tokens=30, completion_tokens=15)
        model = Extractor(dict(subject_text="甲产品", assertion=text, quote=text, confidence=1,
                               attribute="部署方式", polarity="negated"))
        self.reopen({AgentType.DIAGNOSIS: model})
        with patch.object(baseline, "_extract", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            await self.master.prepare_samples(key, samples=rows, baseline_usage=usage)
        self.assertEqual(self.service.load(key).task.usage, usage)
        self.reopen({AgentType.DIAGNOSIS: model})
        with self.assertRaises(projects.TaskTransitionError):
            await self.master.prepare(key, answers=answers(), baseline_usage=usage)
        doc = await self.master.prepare(key)
        self.assertEqual(doc.task.state, "reviewing")
        self.assertEqual(model.calls, 3)
        self.assertEqual(doc.task.usage.model_calls, 6)
        self.assertEqual(doc.task.usage.total_tokens, 63)
        self.assertEqual(artifact(doc, "diagnoses")[0]["answer_id"], "req-0")
