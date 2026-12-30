"""工具优先级、编辑权限和留出输入输出隔离。"""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from agentgeo import agents, llm
from agentgeo.tools.executor import BatchToolExecutor

from tests.fixtures.assets import make_version
from tests.fixtures.entities import make_fact
from tests.fixtures.projects import TEST_BUDGET
from tests.fixtures.samples import QUESTION


class AgentAccessTests(unittest.TestCase):
    def test_priority_resolution(self):
        batch = BatchToolExecutor()
        batch.execute_batch_async = AsyncMock(return_value=[])
        calls = [dict(tool_name="a", target_chunk_index=0, priority_score=0.1),
                 dict(tool_name="b", target_chunk_index=0, priority_score=0.9)]
        asyncio.run(batch.execute_with_conflict_resolution(calls, [], resolution_strategy="priority"))
        self.assertEqual(batch.execute_batch_async.await_args.args[0][0]["tool_name"], "b")

    def test_optimization_tool_policy(self):
        budget = llm.BudgetTracker(TEST_BUDGET)
        model = Mock()
        model.ainvoke = AsyncMock(return_value=llm.ChatResponse(
            content=json.dumps(dict(tool_name="entity_injection", target_chunk_index=0,
                                    fact_ids=["f_deployment"], reasoning="补充部署方式")), model="fake"))
        tool = AsyncMock(return_value=("<p>更新</p>", []))
        optimizer = agents.OptimizationAgent(model, budget,
                       tool_executor=SimpleNamespace(execute_tool_async=tool))
        executor = agents.SimpleTaskExecutor(diagnosis=None, optimization=optimizer,
                                             verification=None, budget=budget)
        plan = agents.ActionPlan(plan_id="p", query_id="q1", target_gap="部署方式",
                                 selected_tool="entity_injection", fact_ids=["f_deployment"])
        values = dict(query=QUESTION, target=make_version(), approved_facts=(make_fact(),), action_plan=plan)
        for key, value in values.items():
            executor.context.put(key, value)
        task = agents.AgentTask(task_id="t", agent=agents.AgentType.OPTIMIZATION,
                                input_refs=tuple(values), allowed_tools=frozenset({"structure_optimization"}))
        result = asyncio.run(executor.execute_task(task))
        self.assertEqual(tool.await_count, 0, result.to_dict())

    def test_direct_holdout(self):
        ctx = agents.ExecutionContext()
        ctx.put("data", "H01", holdout=True)
        with self.assertRaises(agents.ContextPermissionError):
            ctx.get("data")

    def test_holdout_output(self):
        decision = AsyncMock(return_value=agents.DecisionResult(
            action="refine", reason="需复查留出题 H01 的回答", next_steps=("复查 H01",)))
        executor = agents.SimpleTaskExecutor(diagnosis=None, optimization=None, verification=None,
            decision=SimpleNamespace(decide=decision), budget=llm.BudgetTracker(TEST_BUDGET))
        data = agents.DecisionInput(decision_id="d", comparison_analysis=dict(
            metric="target_mention", n_pairs=1, mean_delta_pp=-5, regressed_query_ids=["H01"]))
        executor.context.put("decision_input", data, holdout=True)
        task = agents.AgentTask(task_id="t", agent=agents.AgentType.DECISION,
                               input_refs=("decision_input",), can_access_holdout=True)
        result = asyncio.run(executor.execute_task(task))
        self.assertEqual(result.status, agents.TaskStatus.SUCCESS)
        with self.assertRaises(agents.ContextPermissionError):
            executor.context.get("decision_result")
