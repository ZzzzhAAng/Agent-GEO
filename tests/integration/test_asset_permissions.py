"""资料分权与越权反例。只使用临时项目、本地处理器和固定响应。"""
from __future__ import annotations

import json
import unittest

from agentgeo import agents, knowledge, optimization, projects
from agentgeo.orchestration import EnterpriseMasterAgent

from tests.fixtures.assets import SECRET, internal_asset, replace_text, with_assets
from tests.fixtures.entities import change
from tests.fixtures.models import Answerer, Answers, Model
from tests.fixtures.projects import ProductFixture, plan_for, scope_for
from tests.fixtures.samples import baseline


class AssetPermissions(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.page = self.task.snapshot.asset("product")
        self.private = internal_asset(self.page)
        self.writer = Model("writer")
        self.checker = Model("checker", '{"status":"pass","reasons":["符合依据"]}')
        self.master.models.update({
            agents.AgentType.OPTIMIZATION: self.writer,
            agents.AgentType.VERIFICATION: self.checker,
        })

    def approve(self, doc):
        return self.master.review(doc.task.task_id, actor="审核", approve=True,
                                  review_id=json.loads(doc.artifacts["review"])["review_id"])

    def test_original_internal_edit_rejected_at_product_intake(self):
        intake = change(self.intake(), assets=[internal_asset(self.page, key="product")],
                        allowed_actions=["edit_existing_asset", "observe"],
                        authorized_asset_ids=["product"], edit_tool="entity_injection")
        with self.assertRaisesRegex(ValueError, "公开读取"):
            self.master.create_product(intake, actor="项目")
        self.assertFalse(self.writer.prompts or self.checker.prompts)

    def test_controlled_processing_is_explicit_and_does_not_grant_public_use(self):
        name = "private-model"
        allowed = change(self.private, permissions=dict(read=True, model_ids=[name], use_as_evidence=True))
        for asset, model, trusted in (
            (self.private, name, {name}), (allowed, "other", {"other"}), (allowed, name, set()),
        ):
            with self.subTest(model=model), self.assertRaises(PermissionError):
                knowledge.controlled_model_content(asset, model_id=model, controlled_model_ids=frozenset(trusted))
        self.assertIn(SECRET, knowledge.controlled_model_content(
            allowed, model_id=name, controlled_model_ids=frozenset({name})))
        self.assertFalse(allowed.public_evidence or allowed.publishable or allowed.allows_public_model(name))
        with self.assertRaisesRegex(ValueError, "内部资产"):
            change(allowed, permissions=dict(read=True, publish=True))
        with self.assertRaisesRegex(ValueError, "模型标识"):
            change(allowed, permissions=dict(read=True, model_ids=["*"]))

    def test_read_and_public_evidence_require_separate_permissions(self):
        self.assertNotIn("permissions", self.page.model_dump())
        with self.assertRaisesRegex(ValueError, "未授权读取"):
            with_assets(self.task, change(self.page, permissions=dict(read=False, model_ids=["writer"])))
        intake = self.intake()
        proof = replace_text(self.page, "甲产品支持私有化部署")
        denied = change(proof, permissions=dict(read=True, model_ids=["writer"], publish=True))
        approval = change(intake.approvals["f"], evidence=dict(
            quote="甲产品支持私有化部署", locator="第一行", asset_id=proof.asset_id,
            asset_version_id=proof.active_version_id))
        for asset in (change(proof, visibility="internal"), denied):
            with self.subTest(asset=asset.asset_id), self.assertRaisesRegex(ValueError, "公开事实依据"):
                change(intake, assets=[asset], approvals={"f": approval}).build()
        # 不提供资产 ID 也不能通过已知的受限来源 URL 间接放行。
        source = self.task.snapshot.facts[0].fact.source_ref
        task = with_assets(self.task, self.page, change(self.private, source_url=source))
        self.assertEqual(task.facts_for_generation(), ())
        permitted = change(denied, permissions=dict(read=True, use_as_evidence=True))
        _, scope = change(intake, assets=[permitted], approvals={"f": approval}).build()
        self.assertEqual([f.fact_id for f in scope.task.facts_for_generation()], ["f"])
        self.assertFalse(permitted.publishable or permitted.allows_public_model("writer"))

    def test_restricted_source_anchor_and_public_asset_binding_cannot_hide_private_data(self):
        record = self.task.snapshot.facts[0]
        source = self.private.source_url + "#line-3"
        snapshot = change(self.task.snapshot, assets=[self.page, self.private],
                          facts=[change(record, fact=change(record.fact, source_ref=source))])
        self.assertFalse(change(self.task, snapshot=snapshot).facts_for_generation())
        with self.assertRaisesRegex(ValueError, "内部事实"):
            change(snapshot, facts=[change(record, fact=change(record.fact, visibility="internal"))],
                   assets=[change(self.page, fact_ids=["f"])])

    def test_projected_history_keeps_only_active_public_values_and_valid_references(self):
        old = replace_text(self.page, f"甲产品支持私有化部署。{SECRET}").active_version
        page = change(self.page, versions=[old, self.page.active_version])
        record = self.task.snapshot.facts[0]
        private = change(record, fact=change(record.fact, visibility="internal", value=SECRET))
        current = change(record, revision=2, supersedes_revision=1, evidence=dict(
            asset_id="product", asset_version_id=old.version_id, quote="支持私有化部署", locator="第一行"))
        task = change(self.task, snapshot=change(self.task.snapshot, facts=[private, current], assets=[page]))
        view = knowledge.model_task_view(task, model_id="writer")
        restored = knowledge.EntityOptimizationTask.model_validate_json(view.model_dump_json())
        self.assertNotIn(SECRET, restored.model_dump_json())
        self.assertEqual(restored.facts_for_generation(), task.facts_for_generation())
        self.assertEqual(task.snapshot.current_fact_records(), (current,))
        self.assertEqual(task.snapshot.asset("product").versions[0], old)

    async def test_injected_edit_and_verification_processors_receive_scoped_inputs(self):
        task = with_assets(self.task, self.page, self.private)
        doc = await self.master.prepare(self.start(scope_for(task)), answers=baseline())
        plan = optimization.EntityOptimizationPlan.model_validate(self.master.artifact(doc, "plan"))
        captured = {}

        class Editor(optimization.ApprovedFactInsertionGenerator):
            async def generate(self, **kwargs):
                captured["edit"] = kwargs["task"]
                return await super().generate(**kwargs)

        class Verifier:
            async def verify(self, **kwargs):
                for key in ("task", "accepted_snapshot", "candidate_snapshot", "execution"):
                    captured[key] = kwargs[key]
                return agents.VerificationDecision(status="pass", reasons=["核对通过"])

        executor = optimization.EntityActionExecutor(patch_generator=Editor())
        execution = await executor.execute(task=task, plan=plan)
        verifier = optimization.EntityGroupVerifier(semantic_verifier=Verifier())
        result = await verifier.verify(task=task, execution=execution)
        self.assertEqual(result.status, "pass")
        self.assertEqual(len(captured), 5)
        for name, obj in captured.items():
            with self.subTest(name=name):
                self.assertNotIn(SECRET, obj.model_dump_json())
                type(obj).model_validate_json(obj.model_dump_json())
        self.assertEqual(execution.candidate_snapshot.asset("internal"), self.private)

    async def test_wrong_writer_blocked_before_model_call_or_retry(self):
        for idx, models in enumerate(([], ["other"])):
            page = change(self.page, permissions=dict(read=True, model_ids=models, publish=True))
            task = change(with_assets(self.task, page), task_id=f"unauthorized-{idx}")
            key = self.start(scope_for(task, edit_tool="entity_injection"))
            doc = await self.master.prepare(key, answers=baseline())
            self.assertEqual(doc.task.state, "blocked")
            self.assertEqual(self.master.artifact(doc, "execution")["actions"][0]["reason"], "permission_denied")
            self.assertEqual((doc.task.usage.model_calls, doc.task.usage.rounds), (0, 0))
            self.assertNotIn("review_patch", doc.artifacts)
        self.assertFalse(self.writer.prompts or self.checker.prompts)

    async def test_restricted_fact_source_not_carried_into_public_page_model(self):
        record = self.task.snapshot.facts[0]
        proof = change(self.private, visibility="public", title="证据", source_url=record.fact.source_ref,
                       permissions=dict(read=True, use_as_evidence=True, model_ids=["other"]))
        task = with_assets(self.task, self.page, proof)
        self.assertEqual(len(task.facts_for_generation()), 1)
        key = self.start(scope_for(task, edit_tool="entity_injection"))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "blocked")
        self.assertFalse(self.writer.prompts or self.checker.prompts)

    async def test_writer_access_does_not_grant_verifier_access(self):
        page = change(self.page, permissions=dict(read=True, model_ids=["writer"], publish=True))
        key = self.start(scope_for(with_assets(self.task, page), edit_tool="entity_injection"))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "blocked", doc.events[-1])
        result = self.master.artifact(doc, "verification")
        self.assertEqual(result["findings"][0]["code"], "model_permission_denied")
        self.assertEqual((len(self.writer.prompts), len(self.checker.prompts)), (1, 0))
        self.assertNotIn("review_patch", doc.artifacts)

    async def test_human_approval_does_not_override_publication_policy(self):
        page = change(self.page, permissions=dict(read=True, model_ids=["checker"]))
        key = self.start(scope_for(with_assets(self.task, page)))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
        self.approve(doc)
        reopened = EnterpriseMasterAgent(self.service, approvers=frozenset({"审核"}), publishers=frozenset({"发布"}))
        with self.assertRaisesRegex(projects.ReleaseError, "未授权公开发布"):
            reopened.publish(key, actor="发布")
        self.assertNotIn("release_id", self.service.load(key).artifacts)
        self.assertFalse(self.writer.prompts)

    async def test_unauthorized_retest_processor_receives_no_retrieval(self):
        page = change(self.page, permissions=dict(read=True, model_ids=["checker"], publish=True))
        key = self.start(scope_for(with_assets(self.task, page)))
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        model = Answerer()
        doc = await self.master.retest(key, answerer=model)
        self.assertEqual(doc.task.state, "blocked")
        self.assertFalse(model.questions)
        self.assertNotIn("decision_input", doc.artifacts)

    async def test_external_judge_needs_its_own_grant_before_any_retest_calls(self):
        class ExternalJudge(optimization.RuleBasedRetestJudge):
            model_id = "not-authorized"

        page = change(self.page, permissions=dict(read=True, model_ids=["checker", "fake"], publish=True))
        key = self.start(scope_for(with_assets(self.task, page)))
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        answerer = Answerer()
        doc = await self.master.retest(key, answerer=answerer, judge=ExternalJudge(["甲产品"]))
        self.assertEqual(doc.task.state, "blocked")
        self.assertFalse(answerer.questions)

    async def test_local_judge_can_identify_citations_in_permitted_corpus(self):
        page = change(self.page, permissions=dict(read=True, model_ids=["checker", "fake"], publish=True))
        task = with_assets(self.task, page)
        plan = plan_for(task)
        queries = [change(q, text="制造业ERP系统"+q.text) if q.split == "hidden_validation" else q
                   for q in plan.queries.queries]
        key = self.start(scope_for(task), change(plan, queries=change(plan.queries, queries=queries)))
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        answerer = Answers("甲产品", "甲产品")
        answerer.model_version = "fake"
        doc = await self.master.retest(key, answerer=answerer, judge=optimization.RuleBasedRetestJudge(["甲产品"]))
        rows = json.loads(doc.artifacts["restricted/retest"])["observations"]
        self.assertEqual({r["judgment"]["metrics"]["target_citation"] for r in rows if r["arm"] == "baseline"}, {1})

    async def test_stale_plan_cannot_bypass_executor_or_verifier(self):
        doc = await self.master.prepare(self.start(scope_for(self.task)), answers=baseline())
        plan = optimization.EntityOptimizationPlan.model_validate(self.master.artifact(doc, "plan"))
        execution = optimization.EntityExecutionResult.model_validate(self.master.artifact(doc, "execution"))
        # 模拟旧版未验证的授权范围，直接调用下游，绕开新建任务校验。
        snapshot = change(self.task.snapshot, assets=[internal_asset(self.page, key="product")])
        stale = self.task.model_copy(update={"snapshot": snapshot})
        with self.assertRaises(knowledge.AssetModificationDenied):
            knowledge.require_editable_asset(stale, "product")
        executor = optimization.EntityActionExecutor(patch_generator=optimization.ModelPatchGenerator(self.writer))
        blocked = await executor.execute(task=stale, plan=plan)
        self.assertEqual(blocked.actions[0].reason, "permission_denied")
        self.assertIsNone(blocked.candidate_snapshot)
        self.assertFalse(self.writer.prompts)
        result = await optimization.EntityGroupVerifier().verify(task=stale, execution=execution)
        self.assertIn("candidate_permission_denied", {f.code for f in result.findings})
        self.assertIsNone(result.approval)
