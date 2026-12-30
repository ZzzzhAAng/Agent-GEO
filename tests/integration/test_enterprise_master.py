"""固定原答、离线回答器和本地发布台账的企业流程回归。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agentgeo import agents, knowledge, llm, measurement, projects
from agentgeo.orchestration import EnterpriseMasterAgent, EntityRunScope
from agentgeo.projects import ProjectTaskState as State

from tests.fixtures.entities import NOW, build_entity_task, conflict_task
from tests.fixtures.models import Answerer
from tests.fixtures.projects import plan_for
from tests.fixtures.samples import baseline, make_sample


class EnterpriseFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = projects.ProjectTaskService(projects.ProjectTaskStore(Path(tmp.name)))
        self.master = self.reopen()

    def reopen(self, **kwargs):
        return EnterpriseMasterAgent(
            self.service, approvers=frozenset({"审核"}), publishers=frozenset({"发布"}), **kwargs,
        )

    def start(self, task=None, *, fact_ids=("f",), **kwargs):
        task = task or build_entity_task()
        scope = EntityRunScope(
            run_id="r1", task=task, entity_id="a", relevant_fact_ids={"q1": fact_ids},
        )
        self.master.create(plan=plan_for(task, **kwargs), scope=scope, actor="甲")
        self.service.approve(task.task_id, actor="主管")
        self.service.mark_channel_verified(task.task_id, actor="测试", probe_ref="mock")
        return task.task_id

    def approve(self, doc):
        key = json.loads(doc.artifacts["review"])["review_id"]
        return self.master.review(doc.task.task_id, review_id=key, approve=True, actor="审核")

    async def test_cited_but_incorrect_to_independent_retest(self):
        key = self.start()
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, State.REVIEWING, doc.events[-1])
        diagnoses = self.master.artifact(doc, "diagnoses")
        self.assertEqual(diagnoses[0]["gaps"][0]["category"], "fact_error")
        self.assertEqual(len(self.master.artifact(doc, "plan")["actions"]), 1)
        self.assertEqual(len(self.master.artifact(doc, "execution")["patch_records"]), 1)
        self.service.pause(key, actor="甲")
        with self.assertRaises(projects.TaskTransitionError):
            self.approve(doc)
        self.service.resume(key, actor="甲")
        self.master = self.reopen()
        self.approve(doc)
        doc = self.master.publish(key, actor="发布")
        self.assertEqual(doc.task.state, State.WAITING_RETEST)
        self.assertEqual(self.reopen().publish(key, actor="发布").artifacts["release_id"], "release-001")
        model = Answerer()
        doc = await self.reopen().retest(key, answerer=model)
        self.assertEqual(doc.task.state, State.REPORTED, doc.events[-1])
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "adopt")
        self.assertEqual(set(model.questions), {"h0", "h1"})
        self.assertNotIn("h0", doc.artifacts["decision_input"])
        self.assertEqual(doc.task.usage.model_calls, 12)
        self.assertEqual(doc.task.usage.total_tokens, 120)
        self.assertEqual([e.details["agent"] for e in doc.events if "agent" in e.details],
                         ["diagnosis", "strategy_planning", "optimization", "verification", "decision"])
        self.assertEqual(await self.reopen().retest(key, answerer=model), doc)
        self.assertEqual(len(model.questions), 12)

    async def test_extract_from_frozen_samples_without_reanswering(self):
        text = "甲产品不支持私有化部署"
        samples = [make_sample(run_id="r1", query_version="q-v1", model_version="fake",
                               request_id=f"req-{i}", pair_id=f"pair-{i}", answer=text) for i in range(3)]

        class Extractor:
            async def ainvoke(self, request, *, budget):
                budget.reserve_model_call(100).settle(tokens=30)
                return llm.ChatResponse(model="extractor", content=json.dumps({"claims": [dict(
                    subject_text="甲产品", assertion=text, quote=text, confidence=1,
                    attribute="部署方式", polarity="negated",
                )]}))

        master = self.reopen(models={agents.AgentType.DIAGNOSIS: Extractor()})
        key = self.start()
        usage = projects.BudgetUsage(model_calls=3, prompt_tokens=30, completion_tokens=15)
        with self.assertRaises(ValueError):
            await master.prepare_samples(key, samples=[*samples[:2], samples[0]], baseline_usage=usage)
        doc = await master.prepare_samples(key, samples=samples, baseline_usage=usage)
        self.assertEqual(doc.task.state, State.REVIEWING, doc.events[-1])
        self.assertEqual(doc.task.usage.total_tokens, 135)
        self.assertEqual(json.loads(doc.artifacts["answers"])[0]["cited_source_ids"], ["yunheng"])
        self.assertEqual(self.master.artifact(doc, "diagnoses")[0]["answer_id"], "req-0")

    async def test_no_intervention_when_entity_is_accurate(self):
        key = self.start()
        answers = tuple(a.model_copy(update={
            "cited_source_ids": (), "claims": (a.claims[0].model_copy(update={"cited_source_ids": ()}),)
        }) for a in baseline("affirmed"))
        doc = await self.master.prepare(key, answers=answers)
        self.assertEqual(doc.task.state, State.OBSERVING, doc.events[-1])
        self.assertNotIn("review", doc.artifacts)
        self.assertEqual(json.loads(doc.artifacts["observations"])[0]["reason"], "no_gap")
        with self.assertRaises(projects.TaskTransitionError):
            self.master.publish(key, actor="发布")
        with self.assertRaises(ValueError):
            self.master.observe(key, answers=answers)
        doc = self.master.observe(key, answers=baseline("affirmed", prefix="later"))
        self.assertEqual(doc.task.state, State.REPORTED)
        self.assertIn("natural_observation", doc.artifacts)
        self.assertNotIn("decision_input", doc.artifacts)

    async def test_evidence_request_never_released(self):
        task = build_entity_task().model_copy(update={
            "allowed_actions": frozenset({knowledge.EntityAction.COLLECT_EVIDENCE}),
            "authorized_asset_ids": (),
        })
        key = self.start(task)
        doc = await self.master.prepare(key, answers=baseline(None))
        self.assertEqual(doc.task.state, State.BLOCKED)
        output = self.master.artifact(doc, "execution")
        self.assertEqual(len(output["evidence_requests"]), 1)
        self.assertIsNone(output["candidate_snapshot"])
        self.assertNotIn("approval", doc.artifacts)
        self.assertEqual(await self.reopen().prepare(key), doc)

    async def test_authorized_faq_without_site(self):
        task = build_entity_task()
        task = task.model_copy(update={
            "snapshot": task.snapshot.model_copy(update={"assets": ()}),
            "allowed_actions": frozenset({knowledge.EntityAction.CREATE_ASSET}),
            "authorized_asset_ids": (),
        })
        answers = tuple(a.model_copy(update={
            "cited_source_ids": (), "claims": (a.claims[0].model_copy(update={"cited_source_ids": ()}),)
        }) for a in baseline())
        doc = await self.master.prepare(self.start(task), answers=answers)
        self.assertEqual(doc.task.state, State.REVIEWING, doc.events[-1])
        output = self.master.artifact(doc, "execution")
        self.assertEqual(output["candidate_snapshot"]["assets"][0]["kind"], "faq")
        self.assertEqual(task.snapshot.assets, ())

    async def test_wrong_product_scope_and_hidden_questions_refused(self):
        task = build_entity_task(competitor=True)
        with self.assertRaises(ValueError):
            EntityRunScope(run_id="r", entity_id="b", task=task, relevant_fact_ids={"q1": ("f",)})
        scope = EntityRunScope(run_id="r", entity_id="a", task=task, relevant_fact_ids={"q1": ("f",)})
        plan = plan_for(task)
        with self.assertRaises(ValueError):
            scope.model_copy(update={"task": scope.evaluation_task(plan)}).validate_plan(plan)
        metric = plan.metrics.primary_metric.model_copy(update={"metric_id": "target_citation"})
        with self.assertRaises(ValueError):
            scope.validate_plan(plan.model_copy(update={
                "metrics": plan.metrics.model_copy(update={"primary_metric": metric}),
            }))
        key = self.start(task)
        with self.assertRaises(ValueError):
            await self.master.prepare(key, answers=baseline()[:2])
        self.assertEqual(self.service.load(key).task.state, State.APPROVED)

    async def test_two_asset_group_and_constrained_strategy_ranking(self):
        class Ranker:
            async def ainvoke(self, request, *, budget):
                self.payload = json.loads(request.messages[-1].content)
                budget.reserve_model_call(100).settle(tokens=30)
                return llm.ChatResponse(model="strategy", content=json.dumps({
                    "order": list(reversed(self.payload["actions"])),
                }))

        ranker = Ranker()
        self.master = self.reopen(models={agents.AgentType.STRATEGY_PLANNING: ranker})
        task = conflict_task("owned_editable")
        fact = task.snapshot.facts[0].fact.model_copy(update={
            "fact_id": "sync", "attribute": "数据同步", "value": "支持离线同步",
        })
        extra = knowledge.EntityFact(
            fact=fact, revision=1, recorded_at=NOW,
            evidence=knowledge.FactEvidence(quote="支持离线同步", locator="产品说明"),
        )
        task = task.model_copy(update={"snapshot": task.snapshot.model_copy(update={
            "facts": (*task.snapshot.facts, extra),
        })})
        answers = []
        for answer in baseline():
            quote = "甲产品不支持离线同步"
            start = len(answer.answer_text) + 1
            second = answer.claims[0].model_copy(update={
                "claim_id": f"{answer.answer_id}-sync", "attribute": "数据同步",
                "quote": quote, "assertion": quote, "start": start, "end": start + len(quote),
            })
            answers.append(answer.model_copy(update={
                "answer_text": answer.answer_text + "。" + quote,
                "claims": (*answer.claims, second),
            }))
        key = self.start(task, fact_ids=("f", "sync"))
        doc = await self.master.prepare(key, answers=answers)
        self.assertEqual(doc.task.state, State.REVIEWING, doc.events[-1])
        self.assertEqual(len(ranker.payload["actions"]), 2)
        self.assertNotIn("独立场景", str(ranker.payload))
        patch = json.loads(doc.artifacts["review_patch"])
        self.assertEqual(set(patch["fact_ids"]), {"f", "sync"})
        self.assertEqual(set(json.loads(patch["to_content"])), {"product", "manual"})
        self.assertEqual(doc.task.usage.model_calls, 1)
        self.approve(doc)
        self.master.publish(key, actor="发布")
        doc = await self.master.retest(key, answerer=Answerer())
        self.assertEqual(doc.task.state, State.REPORTED)

    async def test_manual_conflict_overrides_site_preference(self):
        task = conflict_task(control="owned_editable")
        doc = await self.master.prepare(self.start(task), answers=baseline())
        self.assertEqual(doc.task.state, State.REVIEWING, doc.events[-1])
        records = self.master.artifact(doc, "execution")["patch_records"]
        self.assertEqual([p["asset_id"] for p in records], ["manual"])
        self.assertNotIn("不支持", json.loads(doc.artifacts["review_patch"])["to_content"])

    async def test_rejected_rule_patch_never_repeated_or_submitted(self):
        task = conflict_task(control="owned_editable", prefix="按旧口径，")
        doc = await self.master.prepare(self.start(task), answers=baseline())
        self.assertEqual(doc.task.state, State.BLOCKED, doc.events[-1])
        check = self.master.artifact(doc, "verification")
        self.assertEqual(check["status"], "reject")
        self.assertIsNone(check["approval"])
        with self.assertRaises(KeyError):
            self.master.artifact(doc, "execution", attempt=2)
        self.assertNotIn("review", doc.artifacts)
        with self.assertRaises(projects.TaskTransitionError):
            self.master.publish(doc.task.task_id, actor="发布")

    async def test_external_correction_stays_in_manual_review(self):
        task = conflict_task(control="external_read_only")
        doc = await self.master.prepare(self.start(task), answers=baseline())
        self.assertEqual(doc.task.state, State.BLOCKED, doc.events[-1])
        output = self.master.artifact(doc, "execution")
        self.assertEqual(output["correction_tickets"][0]["target_asset_id"], "manual")
        self.assertEqual(output["patch_records"], [])
        self.assertEqual(doc.events[-1].details["outcome"], "draft_only")
        self.assertNotIn("release", doc.artifacts)

    async def test_approval_binding_and_probe(self):
        key = self.start()
        doc = await self.master.prepare(key, answers=baseline())
        with self.assertRaises(projects.ApprovalError):
            self.master.review(key, review_id="old", actor="审核", approve=True)
        with self.assertRaises(projects.TaskTransitionError):
            self.master.publish(key, actor="发布")
        doc = self.approve(doc)
        with self.assertRaises(projects.ReleaseError):
            self.master.publish(key, actor="审核")
        offline = self.reopen(live_probe=lambda _: False)
        failed = offline.publish(key, actor="发布")
        self.assertEqual(failed.task.state, State.AWAITING_PUBLISH)
        with self.assertRaises(projects.TaskTransitionError):
            await offline.retest(key, answerer=Answerer())
        ready = self.reopen().publish(key, actor="发布")
        self.assertEqual(ready.artifacts["release_id"], "release-001")
        self.assertEqual(ready.task.state, State.WAITING_RETEST)
        with self.assertRaises(projects.ReleaseError):
            await offline.retest(key, answerer=Answerer())
        ready.artifacts["review_patch"] = "tampered"
        self.service.store.save(ready)
        with self.assertRaises(projects.ApprovalError):
            await self.reopen().retest(key, answerer=Answerer())

    async def test_model_mismatch_cannot_be_promoted(self):
        key = self.start()
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        doc = await self.reopen().retest(key, answerer=Answerer(model="changed"))
        summary = json.loads(doc.artifacts["decision_input"])["comparison_analysis"]
        raw = json.loads(doc.artifacts["restricted/retest"])
        comparison = raw["comparisons"][0]
        self.assertEqual(comparison["common_valid_pairs"], summary["n_pairs"])
        self.assertEqual(comparison["decision"], "insufficient_evidence")
        self.assertEqual(comparison["pair_coverage"], 0)
        self.assertEqual(len(raw["unresolved"]), raw["planned_answer_slots"])
        self.assertEqual({item["reason"] for item in raw["unresolved"]}, {"model_version_mismatch"})
        self.assertEqual(summary["n_pairs"], 0)
        self.assertIsNone(summary["mean_delta_pp"])
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_guard_regression_blocks_promotion(self):
        class Judge:
            async def judge(self, *, arm, **kwargs):
                return measurement.RetestJudgment(judge_version="judge1", metrics={
                    "target_mention": float(arm == "candidate"),
                }, metric_counts={"fact_error_rate": {"numerator": int(arm == "candidate"), "denominator": 1}})

        key = self.start(protection=[dict(
            metric_id="fact_error_rate", display_name="错误率", description="实体事实错误",
            intent_scope=["discovery"], higher_is_better=False,
        )])
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        doc = await self.master.retest(key, answerer=Answerer(), judge=Judge())
        data = json.loads(doc.artifacts["decision_input"])
        self.assertEqual(data["comparison_analysis"]["protection_failures"], ["fact_error_rate"])
        self.assertEqual(data["comparison_analysis"]["protection_regressions"], ["fact_error_rate"])
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_one_cluster_is_insufficient_despite_repeats(self):
        with self.assertRaisesRegex(ValueError, "语义簇"):
            self.start(hidden=1)
        self.assertFalse(self.service.store.exists("entity-task"))

    async def test_rollback_requires_manual_action_and_checks_restored_base(self):
        key = self.start()
        self.approve(await self.master.prepare(key, answers=baseline()))
        live = self.master.publish(key, actor="发布")
        with self.assertRaises(projects.ReleaseError):
            self.master.rollback(key, actor="审核", reason="撤回")
        doc = self.reopen().rollback(key, actor="发布", reason="撤回")
        record = json.loads(doc.artifacts["rollback"])
        self.assertEqual(record["rollback_to_version_hash"], live.artifacts["base_release"])
        self.assertIsNotNone(record["rollback_verified_at"])
        with self.assertRaises(projects.TaskTransitionError):
            await self.master.retest(key, answerer=Answerer())

    async def test_earlier_release_and_earlier_artifacts(self):
        key = self.start()
        old = self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        # 先校验旧基版被拒。第二轮在第一轮已生效的官网基础上，另行纠正手册。
        with self.assertRaisesRegex(projects.ReleaseError, "product 基版"):
            self.start(build_entity_task().model_copy(update={"task_id": "stale"}))
        live = knowledge.KnowledgeSnapshot.model_validate(self.master.artifact(old, "execution")["candidate_snapshot"])
        second = conflict_task("owned_editable")
        second = second.model_copy(update={"task_id": "round2", "snapshot": live.model_copy(update={
            "assets": (*live.assets, second.snapshot.asset("manual")),
        })})
        other = self.start(second)
        self.approve(await self.master.prepare(other, answers=baseline()))
        updated = self.master.publish(other, actor="发布")
        changes = json.loads(updated.artifacts["release"])["asset_changes"]
        self.assertEqual([item["asset_id"] for item in changes], ["manual"])
        new = knowledge.KnowledgeSnapshot.model_validate(self.master.artifact(updated, "execution")["candidate_snapshot"])
        stale = new.model_copy(update={"assets": (build_entity_task().snapshot.asset("product"), new.asset("manual"))})
        with self.assertRaisesRegex(projects.ReleaseError, "product 基版"):
            self.start(second.model_copy(update={"task_id": "round3", "snapshot": stale}))
        with self.assertRaises(projects.ReleaseError):
            await self.reopen().retest(key, answerer=Answerer())
        self.assertEqual(self.master.artifact(old, "execution"),
                         self.master.artifact(self.service.load(key), "execution"))


    async def test_pause_during_retest_commits_usage_once(self):
        key = self.start()
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        service = self.service

        class Pausing(Answerer):
            async def answer(self, **kwargs):
                if not self.questions:
                    service.pause(key, actor="主管")
                return await super().answer(**kwargs)

        model = Pausing()
        doc = await self.master.retest(key, answerer=model)
        self.assertEqual(doc.task.state, State.PAUSED)
        self.assertEqual(doc.task.paused_from_state, State.DECIDING)
        self.assertEqual(doc.task.usage.model_calls, 12)
        self.service.resume(key, actor="主管")
        doc = await self.reopen().retest(key, answerer=model)
        self.assertEqual(doc.task.state, State.REPORTED)
        self.assertEqual(len(model.questions), 12)

    async def test_budget_carries_across_dispatch_and_restore(self):
        key = self.start()
        doc = await self.master.prepare(
            key, answers=baseline(), baseline_usage=projects.BudgetUsage(model_calls=28),
        )
        self.approve(doc)
        self.master.publish(key, actor="发布")
        doc = await self.reopen().retest(key, answerer=Answerer())
        self.assertEqual(doc.task.state, State.BUDGET_EXHAUSTED)
        self.assertEqual(doc.task.usage.model_calls, 30)
        self.assertNotIn("decision_input", doc.artifacts)

    async def test_unknown_usage_blocks_followup(self):
        class Unknown:
            calls = 0

            async def answer(self, *, budget, **kwargs):
                budget.reserve_model_call(250).settle()
                self.calls += 1
                return measurement.GeneratedAnswer(answer="甲产品", status="ok", model_version="fake")

        key = self.start()
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        model = Unknown()
        doc = await self.master.retest(key, answerer=model)
        self.assertEqual(doc.task.state, State.BLOCKED)
        self.assertEqual(doc.events[-1].action, "reconciliation_required")
        self.assertEqual(model.calls, 1)
        self.assertNotIn("decision_input", doc.artifacts)

    async def test_task_budget_reserves_before_call_and_scopes_output(self):
        budget = llm.BudgetTracker(build_entity_task().budget)
        context = agents.ExecutionContext(project_id="p", run_id="r", entity_id="a")

        class Decision:
            async def decide(self, data):
                budget.reserve_model_call(30).settle(tokens=12)
                return agents.DecisionResult(action="refine", reason="复查")

        executor = agents.SimpleTaskExecutor(
            context=context, budget=budget, diagnosis=None, verification=None,
            optimization=None, decision=Decision(),
        )
        context.put("decision_input", None)
        params = dict(task_id="step", project_id="p", entity_id="a",
                      agent=agents.AgentType.DECISION, input_refs=("decision_input",))
        result = await executor.execute_task(agents.AgentTask(**params, run_id="other"))
        self.assertEqual(result.status, agents.TaskStatus.REJECTED)
        small = agents.AgentTask(**params, run_id="r", budget=agents.TaskBudget(max_tokens=15))
        self.assertEqual((await executor.execute_task(small)).status, agents.TaskStatus.BUDGET_EXCEEDED)
        self.assertEqual(budget.snapshot().model_calls_used, 0)
        result = await executor.execute_task(agents.AgentTask(**params, run_id="r", attempt=2))
        self.assertEqual(result.output_refs, ("p/r/step/2/decision_result",))
        with self.assertRaises(agents.ContextPermissionError):
            context.put(result.output_refs[0], None)
