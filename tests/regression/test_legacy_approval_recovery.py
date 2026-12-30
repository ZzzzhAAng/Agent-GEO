"""用 R01 重构前的固定样本生成的审批档案。保留嵌套产物的原始序列化。"""
import json
import unittest
from pathlib import Path

from agentgeo import projects
from agentgeo.measurement.retest.contracts import snapshot_sha256
from agentgeo.orchestration import EnterpriseMasterAgent, EntityRunScope
from agentgeo.orchestration.workflows.review import restore

from tests.fixtures.models import Answerer
from tests.fixtures.projects import ProductFixture


class LegacyApprovedTaskTests(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        fixture = Path(__file__).parents[1] / "fixtures" / "approved_task_pre_r01.json"
        self.doc = projects.TaskDocument.model_validate_json(fixture.read_bytes())
        self.key = self.doc.task.task_id
        self.service.store.save(self.doc)

    def reopen(self):
        store = projects.ProjectTaskStore(self.service.store.root)
        return EnterpriseMasterAgent(
            projects.ProjectTaskService(store), approvers=frozenset({"审核"}), publishers=frozenset({"发布"}),
        )

    def test_approved_document_preserves_scope_snapshots_and_receipt(self):
        master = self.reopen()
        doc = master.projects.load(self.key)
        self.assertEqual(doc, self.doc)
        self.assertEqual(doc.task.state, "awaiting_publish")
        scope = EntityRunScope.load(doc)
        execution, result, _, record = restore(master._context, doc, scope)
        self.assertEqual(doc.task.plan.plan.entity_scope_sha256,
                         "36f4a3d3fbdaa3e0e23c0904988a1449dd5b030db9901a80b02ce8b4fde8861c")
        self.assertEqual(record.version_hash,
                         "e0437ac43f26eb514212a217e4c32db8a45529a2109796cc5fa3d06b5454ba56")
        self.assertEqual(result.approval.approval_id, "approval-verify-1f62bb15fc2eafb9e1db")
        self.assertEqual(snapshot_sha256(scope.task.snapshot), result.approval.accepted_snapshot_sha256)
        self.assertEqual(snapshot_sha256(execution.candidate_snapshot), result.approval.candidate_snapshot_sha256)

    async def test_restart_publish_retest_and_rollback_are_idempotent(self):
        published = self.master.publish(self.key, actor="发布")
        self.assertEqual(self.reopen().publish(self.key, actor="发布"), published)
        answerer = Answerer()
        report = await self.reopen().retest(self.key, answerer=answerer)
        self.assertEqual(report.task.state, "reported")
        self.assertEqual(self.master.artifact(report, "decision_result")["action"], "adopt")
        self.assertEqual(await self.reopen().retest(self.key, answerer=answerer), report)
        self.assertEqual(len(answerer.questions), 12)
        with self.assertRaises(KeyError):
            self.master.artifact(report, "restricted/retest")
        rolled = self.reopen().rollback(self.key, actor="发布", reason="恢复基版")
        self.assertEqual(rolled.events[-1].action, "rollback_verified")
        self.assertEqual(self.reopen().rollback(self.key, actor="发布", reason="恢复基版"), rolled)
        self.assertEqual(rolled.task.usage, projects.BudgetUsage(
            rounds=1, tool_calls=1, model_calls=12, unclassified_tokens=120,
        ))
        self.assertEqual(rolled.artifacts["approval"], self.doc.artifacts["approval"])

    def test_changed_approved_patch_cannot_be_published_after_restart(self):
        patch = json.loads(self.doc.artifacts["review_patch"])
        patch["patch_id"] += "-changed"
        self.doc.artifacts["review_patch"] = json.dumps(patch, ensure_ascii=False, separators=(",", ":"))
        self.service.store.save(self.doc)
        with self.assertRaisesRegex(projects.ApprovalError, "审核后补丁已变化"):
            self.reopen().publish(self.key, actor="发布")
        self.assertEqual(self.service.load(self.key), self.doc)
