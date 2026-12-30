"""单步派发可脱离企业 Master 运行，不能越权或重复派发。"""
import unittest

from agentgeo import llm
from agentgeo.orchestration.context import AgentType, ContextPermissionError, TaskStatus
from agentgeo.orchestration.dispatcher import SimpleTaskExecutor, build_dispatch, dispatch

from tests.fixtures.projects import ProductFixture, action_plan, scope_for
from tests.fixtures.samples import baseline


class DispatcherTests(ProductFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.scope = scope_for(self.task)
        self.doc = self.service.load(self.start(self.scope))

    def build(self, role, inputs):
        return build_dispatch(
            doc=self.doc, scope=self.scope, role=role, inputs=inputs, attempt=1,
            models={}, budget=llm.BudgetTracker(self.task.budget), tools=frozenset(),
        )

    async def test_single_step_has_scoped_output_and_no_project_side_effect(self):
        executor, job = self.build(AgentType.DIAGNOSIS, {
            "answers": baseline(), "fact_ids": self.scope.relevant_fact_ids, "measurement_mode": "sandbox",
        })
        status, diagnoses, step = await dispatch(executor, job)
        self.assertEqual(status, TaskStatus.SUCCESS)
        self.assertEqual(diagnoses[0].gaps[0].category, "fact_error")
        self.assertEqual(set(step["artifacts"]), {"company/run/entity-task-diagnosis/1/diagnoses"})
        self.assertEqual(step["usage"].model_calls, 0)
        status, value, repeat = await dispatch(executor, job)
        self.assertEqual(status, TaskStatus.REJECTED)
        self.assertIsNone(value)
        self.assertNotIn("artifacts", repeat)
        self.assertEqual(self.service.load(self.task.task_id), self.doc)

    def test_frozen_scope_and_decision_inputs_cannot_be_extended(self):
        with self.assertRaises(ContextPermissionError):
            self.build(AgentType.DIAGNOSIS, {"entity_task": self.task})
        with self.assertRaises(ContextPermissionError):
            self.build(AgentType.DECISION, {"decision_input": {}, "answers": baseline()})
        self.scope = self.scope.model_copy(update={"run_id": "other"})
        with self.assertRaisesRegex(ContextPermissionError, "派发范围"):
            self.build(AgentType.DIAGNOSIS, {"answers": baseline()})

    def test_decision_context_only_contains_aggregate_input(self):
        executor, job = self.build(AgentType.DECISION, {"decision_input": {}})
        self.assertEqual(job.input_refs, ("decision_input",))
        self.assertEqual(executor.context.refs(), job.input_refs)

    async def test_entity_fact_scope_is_checked_before_diagnosis_and_generation(self):
        for role, inputs in (
            (AgentType.DIAGNOSIS, {"answers": baseline(), "fact_ids": {"q1": ("other",)}}),
            (AgentType.OPTIMIZATION, {"plan": action_plan(self.task, fact_ids=("other",))}),
        ):
            with self.subTest(role=role):
                executor, job = self.build(role, inputs)
                status, value, step = await dispatch(executor, job)
                self.assertEqual(status, TaskStatus.REJECTED)
                self.assertIsNone(value)
                self.assertEqual(step["usage"].model_calls, 0)
                self.assertNotIn("artifacts", step)

    def test_old_imports_forward_to_current_types(self):
        from agentgeo.agents import task_graph
        from agentgeo.measurement import retest_contracts
        from agentgeo.measurement.retest import contracts
        from agentgeo.optimization import entity_retest
        from agentgeo.orchestration import analysis
        from agentgeo.orchestration.workflows import decision, retest

        self.assertIs(task_graph.AgentType, AgentType)
        self.assertIs(task_graph.SimpleTaskExecutor, SimpleTaskExecutor)
        self.assertIs(retest_contracts.RetestApproval, contracts.RetestApproval)
        self.assertIs(entity_retest.EntityRetestRunner, retest.EntityRetestRunner)
        self.assertIs(analysis.decision_input, decision.decision_input)
