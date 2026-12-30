"""预算修订、项目记账和企业剩余额度。"""
from decimal import Decimal
import unittest

from agentgeo.projects import BudgetUsage, ProjectTaskState as State, TaskTransitionError
from agentgeo.projects.accounting import remaining_limits

from tests.fixtures.entities import NOW, change
from tests.fixtures.projects import ProductFixture, plan_for, scope_for


class AccountingTests(ProductFixture, unittest.TestCase):
    def test_revision_binds_previous_hash_and_freezes_on_enterprise_approval(self):
        plan = plan_for(self.task)
        doc = self.master.create(plan=plan, scope=scope_for(self.task), actor="立项")
        key = doc.task.task_id
        options = dict(budget=change(plan.budget, max_tokens=700), actor="项目", reason="调整额度")
        amended = self.service.amend_budget(
            key, expected_plan_sha256=doc.task.plan.plan_sha256, now=NOW, **options,
        )
        self.assertEqual(amended.task.plan.plan.plan_version, "2")
        event = amended.events[-1]
        self.assertEqual(event.action, "budget_amended")
        self.assertEqual(event.details["old_plan_sha256"], doc.task.plan.plan_sha256)
        self.assertEqual(event.details["new_plan_sha256"], amended.task.plan.plan_sha256)
        self.assertEqual(amended.task.plan.frozen_at, event.at)
        with self.assertRaisesRegex(TaskTransitionError, "哈希"):
            self.service.amend_budget(key, expected_plan_sha256=doc.task.plan.plan_sha256, **options)
        self.assertEqual(self.service.load(key), amended)
        approved = self.service.approve(key, actor="主管")
        with self.assertRaisesRegex(TaskTransitionError, "获批"):
            self.service.amend_budget(key, **options)
        self.assertEqual(self.service.load(key), approved)

    def test_record_usage_preserves_incomplete_fields_and_stops_once(self):
        key = "simple"
        plan = plan_for(self.task)
        self.service.create_task(task_id=key, plan=plan, actor="立项")
        self.service.approve(key, actor="主管")
        self.service.pause(key, actor="主管")
        delta = BudgetUsage(model_calls=1, unclassified_tokens=10, incomplete_fields=("tokens",))
        with self.assertRaises(TaskTransitionError):
            self.service.record_usage(key, delta, actor="采集")
        self.service.resume(key, actor="主管")
        self.service.record_usage(key, delta, actor="采集")
        over = BudgetUsage(web_searches=1, incomplete_fields=("cost_cny",))
        doc = self.service.record_usage(key, over, actor="采集")
        self.assertEqual(doc.task.state, State.BUDGET_EXHAUSTED)
        self.assertEqual(doc.events[-1].details["unclassified_tokens"], "10")
        self.assertEqual(doc.task.usage, delta.add(over))
        with self.assertRaises(TaskTransitionError):
            self.service.record_usage(key, delta, actor="采集")
        self.assertEqual(self.service.load(key), doc)

    def test_remaining_limits_intersect_before_subtracting_all_usage(self):
        project = change(plan_for(self.task).budget, max_model_calls=4, max_cost_cny=Decimal("2.5"))
        entity = change(self.task.budget, max_tokens=25, max_cost_cny=Decimal("3"))
        used = BudgetUsage(
            rounds=entity.max_rounds, tool_calls=entity.max_tool_calls, model_calls=4,
            prompt_tokens=10, completion_tokens=10, unclassified_tokens=5, cost_cny="2.50",
        )
        limits = remaining_limits(used, project, entity)
        self.assertEqual(set(limits.model_dump().values()), {0})
        for field in ("rounds", "tool_calls", "web_searches", "model_calls", "prompt_tokens", "cost_cny"):
            with self.subTest(field=field):
                self.assertIsNone(remaining_limits(used.add(BudgetUsage(**{field: 1})), project, entity))
        self.assertIsNone(remaining_limits(used, project, change(entity, max_cost_cny=Decimal("2"))))
