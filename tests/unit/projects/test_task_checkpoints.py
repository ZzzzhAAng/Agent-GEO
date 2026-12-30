"""阶段结果与同时到达的暂停、恢复、取消和重复提交。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

from agentgeo.projects import (
    BudgetUsage, ProjectTaskService, ProjectTaskState as State, ProjectTaskStore, TaskTransitionError,
)

from tests.fixtures.projects import ProductFixture, scope_for


class CheckpointTests(ProductFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.key = self.start(scope_for(self.task))
        self.before = self.service.load(self.key)
        self.started = self.service.commit_checkpoint(
            self.key, sequence=len(self.before.events), target=State.APPROVED, action="dispatch_started",
            entity_limits=self.task.budget, artifacts={"started/test": "1"},
        )
        self.result = dict(
            sequence=len(self.started.events), target=State.MEASURING, action="sampled",
            entity_limits=self.task.budget, usage=BudgetUsage(model_calls=1), artifacts={"sample": "ok"},
        )

    def test_concurrent_commits_across_stores_charge_only_once(self):
        peer = ProjectTaskService(ProjectTaskStore(self.service.store.root))
        ready = Barrier(2)

        def commit(service):
            ready.wait(timeout=5)
            try:
                service.commit_checkpoint(self.key, **self.result)
            except TaskTransitionError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(list(executor.map(commit, [self.service, peer])), [True, False])
        doc = peer.load(self.key)
        self.assertEqual(doc.task.usage.model_calls, 1)
        self.assertEqual(len(doc.events), len(self.started.events) + 1)
        self.assertEqual(doc.events[-1].details["refs"], "sample")
        self.assertEqual(doc.artifacts["sample"], "ok")

    def test_pause_and_resume_while_call_in_flight_accepts_one_result(self):
        self.service.pause(self.key, actor="主管")
        self.service.resume(self.key, actor="主管")
        doc = self.service.commit_checkpoint(self.key, **self.result)
        self.assertEqual(doc.task.state, State.MEASURING)
        with self.assertRaises(TaskTransitionError):
            self.service.commit_checkpoint(self.key, **self.result)
        self.assertEqual(self.service.load(self.key), doc)

    def test_cancel_keeps_only_usage_and_ignores_late_output(self):
        self.service.cancel(self.key, actor="主管")
        doc = self.service.commit_checkpoint(self.key, **self.result)
        self.assertEqual(doc.task.state, State.CANCELLED)
        self.assertEqual(doc.events[-1].action, "cancelled_dispatch_accounted")
        self.assertEqual(doc.task.usage.model_calls, 1)
        self.assertNotIn("sample", doc.artifacts)
        with self.assertRaises(TaskTransitionError):
            self.service.commit_checkpoint(self.key, **self.result)
        self.assertEqual(self.service.load(self.key), doc)

    def test_excess_during_pause_is_restricted_and_cannot_resume(self):
        self.service.pause(self.key, actor="主管")
        self.result["usage"] = BudgetUsage(tool_calls=self.task.budget.max_tool_calls + 1)
        doc = self.service.commit_checkpoint(self.key, **self.result)
        self.assertEqual(doc.task.state, State.BUDGET_EXHAUSTED)
        self.assertEqual(doc.task.usage, self.result["usage"])
        self.assertNotIn("sample", doc.artifacts)
        self.assertEqual(doc.artifacts["restricted/audit/sample"], "ok")
        with self.assertRaises(TaskTransitionError):
            self.service.resume(self.key, actor="主管")

    def test_stale_sequence_forbidden_target_and_overwrite_leave_no_trace(self):
        for changes in (
            {"sequence": len(self.before.events)}, {"target": State.LIVE_VERIFIED},
            {"artifacts": {"scope": "replaced"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(TaskTransitionError):
                self.service.commit_checkpoint(self.key, **{**self.result, **changes})
        self.assertEqual(self.service.load(self.key), self.started)
