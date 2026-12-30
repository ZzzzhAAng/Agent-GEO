"""公开证据仅从当前获准来源生成，缺失、过期或私有资料不能进入输出。"""
import unittest

from agentgeo import optimization
from agentgeo.measurement.evidence.fact_binding import validate_product_evidence
from agentgeo.measurement.evidence.public_links import public_source
from tests.fixtures.assets import replace_text
from tests.fixtures.entities import change
from tests.fixtures.projects import ProductFixture, plan_for, scope_for
from tests.fixtures.samples import baseline


class EvidenceLinks(ProductFixture, unittest.IsolatedAsyncioTestCase):
    url = "https://docs.example.org/product?lang=zh&part=1"

    def source_task(self, *, url=None, text="<p>甲产品支持私有化部署。</p>", stale=False, permissions=None):
        url = url or self.url
        target = replace_text(self.task.snapshot.assets[0], "<article><p>甲产品支持私有化部署。</p></article>")
        proof = replace_text(change(target, asset_id="proof", kind="help_page", control="owned_read_only",
                                    permissions=permissions, source_url=url), text)
        record = self.task.snapshot.facts[0]
        record = change(record, fact=change(record.fact, source_ref=url), evidence=dict(
            asset_id=proof.asset_id, asset_version_id=proof.active_version_id,
            quote="支持私有化部署", locator="内部审核记录"))
        if stale:
            current = change(proof.active_version, version_id="proof-v2")
            proof = change(proof, versions=[proof.active_version, current], active_version_id=current.version_id)
        return change(self.task, allowed_actions=["edit_existing_asset", "collect_evidence"],
                      allowed_edit_tools=["evidence_linking"],
                      snapshot=change(self.task.snapshot, facts=[record], assets=[target, proof]))

    async def test_auto_links_only_the_reviewed_url_and_repeats_without_changes(self):
        task = self.source_task()
        plan = plan_for(task)
        key = self.start(scope_for(task, edit_tool="auto"), change(
            plan, project=change(plan.project, allowed_edit_tools=["evidence_linking"])))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
        plan = optimization.EntityOptimizationPlan.model_validate(self.master.artifact(doc, "plan"))
        result = optimization.EntityExecutionResult.model_validate(self.master.artifact(doc, "execution"))
        content = result.candidate_snapshot.asset("product").active_version.content
        self.assertEqual(content.count("<a "), 1)
        self.assertIn(self.url.replace("&", "&amp;"), content)
        self.assertNotIn("内部审核记录", content)
        self.assertNotIn("proof-fixture", content)
        self.assertIn("proof-fixture", result.patch_records[0].summary)
        self.assertEqual((doc.task.usage.tool_calls, doc.task.usage.model_calls), (1, 0))
        again = await optimization.EntityActionExecutor().execute(
            task=change(task, snapshot=result.candidate_snapshot), plan=plan)
        self.assertEqual(again.stop_reason, "no_content_change")

    async def test_an_existing_inline_reference_is_not_repeated(self):
        task = self.source_task()
        page = replace_text(task.snapshot.asset("product"),
                            f'<p>甲产品支持私有化部署。<a href="{self.url}">手册</a></p>')
        task = change(task, snapshot=change(task.snapshot, assets=[page, task.snapshot.asset("proof")]))
        doc = await self.master.prepare(self.start(scope_for(task, edit_tool="evidence_linking")), answers=baseline())
        self.assertEqual(doc.task.state, "observing")
        self.assertEqual(self.master.artifact(doc, "execution")["stop_reason"], "no_content_change")

    async def test_stale_version_routes_to_an_unsent_evidence_request(self):
        task = self.source_task(stale=True)
        doc = await self.master.prepare(self.start(scope_for(task, edit_tool="evidence_linking")), answers=baseline())
        self.assertEqual(doc.task.state, "blocked")
        execution = self.master.artifact(doc, "execution")
        self.assertEqual(execution["evidence_requests"][0]["status"], "draft_not_sent")
        self.assertFalse(execution["patch_records"])
        self.assertEqual(doc.task.usage.tool_calls, 0)

    def test_short_quote_cannot_hide_restrictions_or_retractions(self):
        for sentence in (
            "甲产品支持私有化部署，但仅限企业版。",
            "甲产品支持私有化部署。但只对已签约客户开放。",
            "甲产品支持私有化部署，仅限已签约客户。",
            "甲产品支持私有化部署；试用版除外。",
            "仅在年付时，甲产品支持私有化部署。",
            "甲产品支持私有化部署的说法不正确。",
            "甲产品支持私有化部署，这一说法并不属实。",
            "甲产品支持私有化部署。上述说法有误。",
            "甲产品支持私有化部署吗？不支持。",
        ):
            with self.subTest(sentence=sentence):
                task = self.source_task(text=f"<p>{sentence}</p>")
                fact = task.snapshot.facts[0].fact
                self.assertIsNone(public_source(task, fact, "product"))
                with self.assertRaisesRegex(ValueError, "证据"):
                    validate_product_evidence(task.snapshot, fact.entity_id)

    def test_repeated_quote_requires_consistent_context_in_every_occurrence(self):
        task = self.source_task(text="<p>甲产品支持私有化部署。</p>"
                                     "<p>甲产品支持私有化部署，但仅限企业版。</p>")
        self.assertIsNone(public_source(task, task.snapshot.facts[0].fact, "product"))
        with self.assertRaisesRegex(ValueError, "证据"):
            validate_product_evidence(task.snapshot, "a")

    async def test_limited_source_requests_evidence_instead_of_generating_a_general_claim(self):
        task = self.source_task(text="<p>甲产品支持私有化部署，但仅限企业版。</p>")
        page = replace_text(task.snapshot.asset("product"), "<p>甲产品简介。</p>")
        task = change(task, snapshot=change(task.snapshot, assets=[page, task.snapshot.asset("proof")]))
        doc = await self.master.prepare(self.start(scope_for(task, edit_tool="evidence_linking")), answers=baseline())
        self.assertEqual(doc.task.state, "blocked")
        self.assertFalse(self.master.artifact(doc, "execution")["patch_records"])
        self.assertNotIn("review_patch", doc.artifacts)

    def test_unrelated_restrictions_do_not_change_the_target_assertion(self):
        for text in ("甲产品支持私有化部署，乙产品仅限企业版使用。",
                     "甲产品支持私有化部署。售后服务仅限已签约客户。"):
            with self.subTest(text=text):
                task = self.source_task(text=f"<p>{text}</p>")
                validate_product_evidence(task.snapshot, "a")
                self.assertIsNotNone(public_source(task, task.snapshot.facts[0].fact, "product"))

    def test_link_validation_needs_public_access_a_current_page_and_unambiguous_evidence(self):
        for args in (dict(url="file:///notes"), dict(url="https://owner:secret@example.org/"),
                     dict(url="http://127.0.0.1/doc"), dict(url="https://docs.internal/x"),
                     dict(permissions={"read": True}), dict(text="<p>甲产品不支持私有化部署。</p>"),
                     dict(text="<p hidden>甲产品支持私有化部署。</p>"),
                     dict(text="<p>乙产品支持私有化部署。</p>")):
            with self.subTest(args=args):
                task = self.source_task(**args)
                self.assertIsNone(public_source(task, task.snapshot.facts[0].fact, "product"))

    async def test_link_or_body_tampering_cannot_receive_approval(self):
        task = self.source_task()
        doc = await self.master.prepare(self.start(scope_for(task, edit_tool="evidence_linking")), answers=baseline())
        result = optimization.EntityExecutionResult.model_validate(self.master.artifact(doc, "execution"))
        candidate = result.candidate_snapshot
        page = candidate.asset("product")
        for old, new in (("https://docs.example.org/product", "https://docs.example.org/pro"),
                         ("查看依据", "未经审核"), ("<article>", "<article><p>附加声明</p>")):
            changed = replace_text(page, page.active_version.content.replace(old, new), same_version=True)
            changed = change(page, versions=[*page.versions[:-1], changed.active_version])
            modified = change(candidate, assets=[changed, candidate.asset("proof")])
            execution = change(result, candidate_snapshot=modified)
            check = await optimization.EntityGroupVerifier().verify(task=task, execution=execution)
            self.assertIsNone(check.approval)
            self.assertIn("invalid_evidence_link", {f.code for f in check.findings})
