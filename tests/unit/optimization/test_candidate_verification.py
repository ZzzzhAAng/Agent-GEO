"""核验凭据与候选准入。"""
from __future__ import annotations

import unittest

from agentgeo import agents, llm, optimization
from agentgeo.measurement import RetrievalConfig
from agentgeo.optimization.execution.contracts import PatchProposal
from agentgeo.optimization.verification.admission import CandidateAdmissionError, validate_candidate
from agentgeo.optimization.verification.consistency_checks import check_consistency
from agentgeo.optimization.verification.fact_checks import check_edit, check_facts
from agentgeo.optimization.verification.permission_checks import require_candidate_access
from agentgeo.optimization.verification.version_checks import check_versions

from tests.fixtures.assets import make_version, replace_text, with_assets
from tests.fixtures.entities import NOW, build_entity_task, change, conflict_task, make_fact, with_scope
from tests.fixtures.projects import action_plan


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    def test_hidden_fact_cannot_verify_a_page_edit(self):
        original = make_version()
        fact = make_fact()
        result = check_edit(original=original, approved_facts=(fact,), fact_ids=(fact.fact_id,),
                            candidate_html=original.html + f'<p>新介绍</p><div hidden>{fact.statement()}</div>')
        self.assertEqual(result.status, "reject")

    async def test_no_verification_no_adoption(self):
        data = agents.DecisionInput(
            decision_id="d", comparison_analysis=dict(
                metric="target_mention", n_pairs=50, mean_delta_pp=15,
                ci95_low_pp=7, ci95_high_pp=19,
            ),
        )
        result = await agents.DecisionAgent(None, llm.BudgetTracker(build_entity_task().budget)).decide(data)
        self.assertEqual(result.action, "refine")


class GroupRuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.task = build_entity_task()
        self.execution = await optimization.EntityActionExecutor().execute(
            task=self.task, plan=action_plan(self.task), now=NOW,
        )
        self.candidate = self.execution.candidate_snapshot
        self.verifier = optimization.EntityGroupVerifier()

    def test_permission_is_checked_against_original_task(self):
        stale = change(self.task, authorized_asset_ids=[])
        with self.assertRaises(PermissionError):
            require_candidate_access(self.execution, stale)
        require_candidate_access(self.execution, self.task)

    async def test_modified_patch_cannot_acquire_credentials(self):
        patch, = self.execution.patch_records
        altered = change(self.execution, patch_records=[change(patch, new_content_sha256="0" * 64)])
        findings, assets = check_versions(self.task, altered, self.candidate)
        self.assertEqual(assets, ("product",))
        self.assertIn("content_hash_mismatch", {f.code for f in findings})
        result = await self.verifier.verify(task=self.task, execution=altered)
        self.assertEqual(result.status, "reject")
        self.assertIsNone(result.approval)
        self.assertEqual(result.retained_snapshot, self.task.snapshot)
        with self.assertRaises(optimization.RetestAdmissionError):
            optimization.EntityRetestRunner.validate_admission(
                task=self.task, execution=altered, approval=result.approval,
            )

    async def test_admission_rechecks_both_fingerprints_permissions_and_patch(self):
        result = await self.verifier.verify(task=self.task, execution=self.execution)
        approval = result.approval
        validate_candidate(task=self.task, execution=self.execution, approval=approval)
        patch, = self.execution.patch_records
        altered = change(self.execution, patch_records=[change(patch, new_content_sha256="0" * 64)])
        for task, execution, receipt in (
            (self.task, altered, approval),
            (change(self.task, authorized_asset_ids=[]), self.execution, approval),
            (self.task, self.execution, change(approval, accepted_snapshot_sha256="0" * 64)),
            (self.task, self.execution, change(approval, candidate_snapshot_sha256="0" * 64)),
            (self.task, self.execution, change(approval, execution_id="other")),
            (self.task, self.execution, change(approval, plan_id="other")),
        ):
            inputs = dict(task=task, execution=execution, approval=receipt)
            with self.assertRaises(CandidateAdmissionError):
                validate_candidate(**inputs)
            with self.assertRaises(optimization.RetestAdmissionError):
                optimization.EntityRetestRunner.validate_admission(**inputs)

    def test_changed_fact_snapshot_is_detected_independently(self):
        candidate = self.candidate.model_copy(update={"facts": ()})
        findings = check_facts(self.task, self.execution, candidate)
        self.assertIn("facts_changed", {f.code for f in findings})

    def test_other_public_source_is_checked_in_full(self):
        task = conflict_task("owned_editable")
        findings = check_consistency(task, task.snapshot, RetrievalConfig())
        self.assertIn(("manual", "cross_source_conflict"), {(f.asset_id, f.code) for f in findings})

    async def test_invisible_only_patch_cannot_reuse_existing_visible_support(self):
        raw = "<p>甲产品支持私有化部署。</p><!--<p>甲产品不支持私有化部署。</p>-->"
        task = with_assets(self.task, replace_text(self.task.snapshot.asset("product"), raw))
        patch = PatchProposal(content=raw.replace("不支持", "支持"), fact_ids=["f"],
                              summary="纠正否定句", generator_version="approved-fact-correction-v1")
        result = await optimization.EntityActionExecutor().execute(
            task=task, plan=action_plan(task), proposals={"a": patch})
        verification = await self.verifier.verify(task=task, execution=result)
        self.assertIsNone(verification.approval)
        self.assertIn("no_visible_fact_change", {f.code for f in verification.findings})

    def test_other_sources_cannot_retract_or_narrow_an_unconditional_claim(self):
        page = self.task.snapshot.asset("product")
        for sentence in ("甲产品支持私有化部署的说法不正确。", "甲产品支持私有化部署，但仅限企业版。",
                         "甲产品支持私有化部署？答案是否定的。"):
            with self.subTest(sentence=sentence):
                guide = replace_text(change(page, asset_id="guide", control="owned_read_only"), f"<p>{sentence}</p>")
                task = with_assets(self.task, page, guide)
                findings = check_consistency(task, task.snapshot, RetrievalConfig())
                self.assertIn("guide", {f.asset_id for f in findings})

    async def test_adding_the_approved_number_cannot_hide_an_old_value_or_unit(self):
        for term in ("15天", "30周", "130天", "15.5天"):
            task = build_entity_task(unit=True)
            asset = replace_text(task.snapshot.asset("product"), f"<p>甲产品服务期限为{term}。</p>")
            task = with_assets(task, asset)
            execution = await optimization.EntityActionExecutor().execute(task=task, plan=action_plan(task))
            result = await self.verifier.verify(task=task, execution=execution)
            self.assertIsNone(result.approval, term)
            self.assertIn("cross_source_conflict", {f.code for f in result.findings})

    def test_numeric_checks_respect_the_attribute_owner_and_version(self):
        task = with_scope(build_entity_task(unit=True), conditions=["企业版"])
        for text in ("乙产品企业版服务期限为15天。", "甲产品标准版服务期限为15天。",
                     "甲产品企业版试用期限为15天。", "甲产品企业版服务期限为30天。",
                     "甲产品企业版服务期限为30天.", "甲产品企业版服务期限为30.00 天。"):
            page = replace_text(task.snapshot.asset("product"), f"<p>{text}</p>")
            self.assertFalse(check_consistency(task, with_assets(task, page).snapshot, RetrievalConfig()), text)

    async def test_pass_requires_matching_record_and_complete_group(self):
        result = await self.verifier.verify(task=self.task, execution=self.execution)
        self.assertEqual("pass", result.status)
        for updates in (dict(verified_asset_ids=[]), dict(execution_verifiable=False),
                        dict(approval=change(result.approval, verification_record_id="unrelated")),
                        dict(findings=[dict(code="open", message="尚未核对")])):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                change(result, **updates)

    async def test_missing_semantic_check_cannot_issue_an_approval(self):
        required = optimization.EntityGroupVerifier(require_semantic=True)
        result = await required.verify(task=self.task, execution=self.execution)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.approval)
