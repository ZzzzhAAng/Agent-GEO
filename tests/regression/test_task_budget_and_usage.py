"""任务额度、模型缺失用量和并发记账。"""
from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace

from agentgeo import agents, llm, projects

from tests.fixtures.models import FakeCompletions, fake_response, request
from tests.fixtures.projects import TEST_BUDGET, start_project


class TaskBudgetTests(unittest.TestCase):
    def test_ordered_usage(self):
        with TemporaryDirectory() as directory:
            service = projects.ProjectTaskService(projects.ProjectTaskStore(Path(directory)))
            before = start_project(service)
            for name in ("A", "B"):
                service.record_usage("t", projects.BudgetUsage(model_calls=1, prompt_tokens=10), actor=name)
            after = service.load("t")
            self.assertEqual((after.task.usage.model_calls, len(after.events)-len(before.events),
                              after.task.state.value), (2, 2, "budget_exhausted"))

    def test_project_usage_race(self):
        barrier = Barrier(2)

        class CoordinatedStore(projects.ProjectTaskStore):
            # 只控制两个线程在读完同一版文件后继续执行，不改变数据或写入逻辑。
            wait_for_peer = False

            def load(self, task_id):
                doc = super().load(task_id)
                if self.wait_for_peer:
                    from threading import BrokenBarrierError
                    try:
                        barrier.wait(timeout=3)
                    except BrokenBarrierError:
                        pass
                return doc

        with TemporaryDirectory() as root:
            store = CoordinatedStore(Path(root))
            service = projects.ProjectTaskService(store)
            before = start_project(service)
            store.wait_for_peer = True
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(service.record_usage, "t", projects.BudgetUsage(
                    model_calls=1, prompt_tokens=10), actor=name) for name in ("A", "B")]
                for job in jobs:
                    job.result()
            store.wait_for_peer = False
            after = service.load("t")
            self.assertEqual((after.task.usage.model_calls, len(after.events)-len(before.events),
                              after.task.state.value), (2, 2, "budget_exhausted"))

    def test_missing_usage(self):
        completions = FakeCompletions(fake_response(usage=None))
        model = llm.OpenAICompatibleModel(
            base_url="https://example.invalid", api_key="offline", model="fake",
            client=SimpleNamespace(chat=SimpleNamespace(completions=completions)))
        with TemporaryDirectory() as directory:
            ledger = llm.BudgetLedger(Path(directory)/"budget.db", run_id="demo", limits=TEST_BUDGET)
            try:
                model.invoke(request(), budget=ledger)
                snapshot = ledger.snapshot()
            finally:
                ledger.close()
        self.assertGreater(snapshot.tokens_unreconciled, 0, snapshot)

    def test_task_budget(self):
        budget = llm.BudgetTracker(TEST_BUDGET)

        class Decision:
            async def decide(self, data):
                budget.reserve_model_call(80).settle(tokens=80)
                return agents.DecisionResult(action="refine", reason="样本不足")

        executor = agents.SimpleTaskExecutor(diagnosis=None, optimization=None, verification=None,
                                             decision=Decision(), budget=budget)
        data = agents.DecisionInput(decision_id="d", comparison_analysis=dict(
            metric="target_mention", n_pairs=1, mean_delta_pp=-5))
        executor.context.put("decision_input", data)
        task = agents.AgentTask(task_id="t", agent=agents.AgentType.DECISION,
                                input_refs=("decision_input",), budget=agents.TaskBudget(max_tokens=10))
        result = asyncio.run(executor.execute_task(task))
        self.assertFalse(executor.context.has("decision_result"), result.to_dict())
