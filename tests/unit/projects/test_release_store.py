"""本地发布历史的旧文件兼容、命名隔离和异常恢复。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agentgeo import projects
from agentgeo.core import sha256_text
from agentgeo.projects.release_store import SandboxReleaseStore

from tests.fixtures.assets import content_patch
from tests.fixtures.projects import releases


class ReleaseStoreTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.tasks = projects.ProjectTaskStore(Path(root.name))
        self.store = SandboxReleaseStore(self.tasks)
        self.approvals = projects.ApprovalService()

    def session(self, project="项目甲", entity="产品甲", **kwargs):
        return self.store.releases(
            project, entity, self.approvals, allowed_publishers=frozenset({"发布"}), **kwargs,
        )

    def old_path(self):
        key = sha256_text(json.dumps(["项目甲", "产品甲"]))
        return self.tasks.root / "_sandbox" / f"{key}.json"

    def test_old_json_is_read_without_rewriting_and_isolated_by_both_ids(self):
        service, _, last = releases()
        previous = json.dumps([r.model_dump(mode="json") for r in service.releases()], indent=2)
        path = self.old_path()
        path.write_text(previous, encoding="utf-8")
        with self.session() as restored:
            self.assertEqual(restored.releases(), service.releases())
            self.assertTrue(restored.may_start_retest(last))
        self.assertEqual(path.read_text(encoding="utf-8"), previous)
        for project, entity in (("项目乙", "产品甲"), ("项目甲", "产品乙")):
            with self.session(project, entity) as isolated:
                self.assertEqual(isolated.releases(), ())
        self.assertEqual(list(path.parent.glob("*.json")), [path])

    def test_probe_exception_preserves_published_pointer_for_retry(self):
        patch = content_patch(1)
        key = self.approvals.submit_for_review(
            projects.change_set_from_patch(patch), (), patch, submitted_by="提交",
        )
        version = self.approvals.approve(key, "审核")

        def unavailable(_):
            raise TimeoutError("生效探测中断")

        with self.assertRaises(TimeoutError):
            with self.session(live_probe=unavailable, initial_version_hash="base") as service:
                release = service.publish(version, "发布")
                service.verify_live(release)
        self.store = SandboxReleaseStore(self.tasks)
        with self.session() as recovered:
            self.assertEqual(len(recovered.releases()), 1)
            self.assertEqual(recovered.current_version_hash, version)
            self.assertFalse(recovered.may_start_retest(release))
            self.assertTrue(recovered.verify_live(release))
        with self.session() as reopened:
            self.assertTrue(reopened.may_start_retest(release))
            reopened.rollback(release, "base", actor="发布", reason="测试回滚")
            self.assertTrue(reopened.verify_rollback(release))
        self.assertEqual(json.loads(self.old_path().read_text())[0]["status"], "rolled_back")
        with self.session() as after:
            self.assertEqual(after.current_version_hash, "base")
            self.assertFalse(after.may_start_retest(release))

    def test_invalid_history_cannot_be_replaced_by_an_empty_ledger(self):
        path = self.old_path()
        path.write_text("[{}]", encoding="utf-8")
        with self.assertRaises(ValueError):
            with self.session():
                self.fail("损坏历史不能开启发布事务")
        self.assertEqual(path.read_text(encoding="utf-8"), "[{}]")
