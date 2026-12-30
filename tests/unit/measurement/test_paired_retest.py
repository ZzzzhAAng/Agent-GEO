"""复测串行顺序、重试核账、失败保留及模型隔离。"""
import unittest

from agentgeo import llm, measurement, optimization
from agentgeo.core import sha256_text
from agentgeo.measurement.retest.corpus import prepare_corpora
from agentgeo.measurement.retest.judge import RuleBasedRetestJudge
from agentgeo.measurement.retest.sampling import plan_slots
from agentgeo.orchestration.workflows.retest import EntityRetestRunner

from tests.fixtures.entities import NOW, build_entity_task, change
from tests.fixtures.models import Answerer
from tests.fixtures.projects import action_plan


class InvalidFirstLabel(Answerer):
    async def answer(self, **kwargs):
        answer = await super().answer(**kwargs)
        if len(self.questions) == 1:
            return change(answer, cited_labels=("R100",))
        return answer


class RetestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.task = build_entity_task()
        self.execution = await optimization.EntityActionExecutor().execute(
            task=self.task, plan=action_plan(self.task), now=NOW,
        )
        result = await optimization.EntityGroupVerifier().verify(task=self.task, execution=self.execution)
        self.approval = result.approval
        self.judge = RuleBasedRetestJudge(target_aliases=("甲产品",))

    async def measure(self, answerer, *, budget=None, run_id=None, judge=None):
        return await EntityRetestRunner(answerer=answerer, judge=judge or self.judge).run(
            task=self.task, execution=self.execution, approval=self.approval, run_id=run_id,
            budget=budget or llm.BudgetTracker(self.task.budget),
        )

    async def test_alternating_arms_and_stable_replay(self):
        slots = plan_slots(self.task)
        self.assertEqual([s.arm for s in slots],
                         ["baseline", "candidate", "candidate", "baseline", "baseline", "candidate"])
        result = await self.measure(Answerer())
        self.assertEqual([(o.arm, o.repeat) for o in result.observations], [(s.arm, s.repeat) for s in slots])
        # R12 的同一组固定输入，包含请求身份、语料指纹、判分与配对计数。
        self.assertEqual(sha256_text(result.model_dump_json(round_trip=True)),
                         "8ee07ad0db2871500fcb7f90ad45bf79894f27bfbbb065bd82a14fd70c399986")

    async def test_invalid_label_retry_is_billed_once_per_attempt(self):
        ledger = llm.BudgetLedger(":memory:", run_id="run", limits=self.task.budget)
        self.addCleanup(ledger.close)
        result = await self.measure(InvalidFirstLabel(), budget=ledger, run_id="run")
        self.assertEqual(ledger.operation_call_count("run:baseline:q1:1"), 2)
        self.assertEqual(result.retry_count, 1)
        self.assertEqual(len(result.attempts), 7)
        self.assertEqual(result.attempts[0].status.value, "invalid_response")
        self.assertEqual(result.observations[0].answer_id, result.attempts[1].answer_id)
        self.assertEqual(len({a.request_id for a in result.attempts}), 7)
        self.assertEqual(result.comparisons[0].common_valid_pairs, 3)

    async def test_exhausted_retry_keeps_attempt_and_unfinished_slots(self):
        budget = llm.BudgetTracker(change(self.task.budget, max_model_calls=1))
        result = await self.measure(InvalidFirstLabel(), budget=budget)
        self.assertEqual(result.stop_reason, "budget_exhausted")
        self.assertEqual(len(result.attempts), 1)
        self.assertEqual(result.observations, ())
        self.assertEqual(len(result.unresolved), 6)
        self.assertEqual(budget.snapshot().tokens_used, 10)

    async def test_generation_failures_keep_completed_and_unattempted_slots(self):
        class Offline:
            async def answer(self, **kwargs):
                raise ValueError("offline")

        result = await self.measure(Offline())
        self.assertEqual(result.stop_reason, "consecutive_generation_failures")
        self.assertEqual((len(result.attempts), len(result.observations)), (6, 3))
        self.assertEqual(len(result.unresolved), 6)
        self.assertEqual(sum(r.answer_id is None for r in result.unresolved), 3)
        self.assertEqual(result.comparisons[0].common_valid_pairs, 0)

    async def test_judge_failure_keeps_answer_and_excludes_pair(self):
        class FailingJudge:
            async def judge(self, **kwargs):
                raise ValueError("offline")

        result = await self.measure(Answerer(), judge=FailingJudge())
        self.assertEqual(len(result.observations), 6)
        self.assertEqual(result.retry_count, 0)
        self.assertEqual({r.reason for r in result.unresolved}, {"judge_error:ValueError"})
        self.assertEqual(result.comparisons[0].common_valid_pairs, 0)

    def test_changed_snapshot_id_alone_has_no_visible_effect(self):
        snapshot = change(self.task.snapshot, snapshot_id="new-id")
        corpora = prepare_corpora(
            task=self.task, candidate_snapshot=snapshot, config=measurement.RetrievalConfig(),
            changed_fact_ids=frozenset(), answerer=Answerer(), judge=self.judge,
        )
        self.assertNotEqual(corpora.baseline.corpus_id, corpora.candidate.corpus_id)
        self.assertTrue(corpora.unchanged)
