"""补丁事实清单、发布版本和回滚凭据。"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agentgeo import projects

from tests.fixtures.assets import content_patch
from tests.fixtures.entities import make_fact
from tests.fixtures.projects import releases, start_project


class PatchReleaseTests(unittest.TestCase):
    def test_patch_facts(self):
        patch = content_patch(1, ("f_deployment",))
        change = projects.change_set_from_patch(patch)
        fact = make_fact(visibility="internal", review_status="pending",
                         reviewed_at=None, reviewed_by=None)
        reviews = projects.ApprovalService()
        try:
            rid = reviews.submit_for_review(change, [fact], patch)
            version = reviews.approve(rid, "审核人")
            service = projects.ReleaseService(approvals=reviews)
            publication = service.publish(version, "发布人")
        except (projects.ApprovalError, projects.ReleaseError, ValueError):
            return
        self.fail(f"补丁引用内部待审事实，仍取得模拟发布单 {publication}")

    def test_fact_list_mismatch(self):
        patch = content_patch(1, ("f_deployment",))
        change = projects.ChangeSet(**{**projects.change_set_from_patch(patch).model_dump(), "fact_ids": ()})
        reviews = projects.ApprovalService()
        with self.assertRaises((projects.ApprovalError, ValueError)):
            reviews.submit_for_review(change, [], patch)

    def test_stale_release(self):
        service, old, current = releases()
        self.assertTrue(service.may_start_retest(current))
        self.assertEqual((service.verify_live(old), service.may_start_retest(old)), (False, False))

    def test_stale_rollback(self):
        service, old, current = releases()
        with self.assertRaises(projects.ReleaseError, msg="历史单不能覆盖当前生效版本"):
            service.rollback(old, service.release(old).previous_version_hash, actor="发布人")
        self.assertEqual(service.current_version_hash, service.release(current).version_hash)

    def test_live_verification_required(self):
        states = projects.ProjectTaskState
        with TemporaryDirectory() as directory:
            service = projects.ProjectTaskService(projects.ProjectTaskStore(Path(directory)))
            start_project(service)
            for state in [states.ANALYZED, states.EDITING, states.REVIEWING, states.AWAITING_PUBLISH,
                          states.LIVE_VERIFIED, states.WAITING_RETEST, states.REMEASURING]:
                try:
                    service.transition("t", state, actor="test")
                except projects.TaskTransitionError:
                    return
            self.fail(f"没有发布单与生效凭据，仍进入 {service.load('t').task.state.value}")
