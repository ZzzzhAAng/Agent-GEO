"""企业实体效果判定、候选核验和跨轮基版。使用临时项目和固定回答。"""
from __future__ import annotations

import json
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentgeo import agents, knowledge, llm, measurement, optimization, projects
from agentgeo.agents.base import AgentOutputError
from agentgeo.knowledge.resolution import target_mention
from agentgeo.measurement.metrics.comparison import compare_intents, summarize_metric
from agentgeo.orchestration import EnterpriseMasterAgent, EntityRunScope

from tests.fixtures.assets import replace_text
from tests.fixtures.entities import build_entity_task, change, conflict_task, with_scope
from tests.fixtures.models import Answerer, Answers
from tests.fixtures.projects import error_plan, plan_for
from tests.fixtures.samples import baseline, scoped_denial


class EntityAcceptance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store = TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.service = projects.ProjectTaskService(projects.ProjectTaskStore(Path(store.name)))
        self.master = self.connect()

    def connect(self, **options):
        return EnterpriseMasterAgent(self.service, approvers=frozenset({"审核"}),
                                     publishers=frozenset({"发布"}), **options)

    def start(self, task, plan=None, **kwargs):
        scope = EntityRunScope(run_id=task.task_id, entity_id="a", task=task,
                               relevant_fact_ids={"q1": ("f",)}, **kwargs)
        self.master.create(plan=plan or plan_for(task), scope=scope, actor="甲")
        self.service.approve(task.task_id, actor="甲")
        self.service.mark_channel_verified(task.task_id, actor="测试", probe_ref="mock")
        return task.task_id

    def approve(self, doc):
        return self.master.review(doc.task.task_id, review_id=json.loads(doc.artifacts["review"])["review_id"],
                                  actor="审核", approve=True)

    async def release(self, task, plan=None):
        key = self.start(task, plan)
        self.approve(await self.master.prepare(key, answers=baseline()))
        return self.master.publish(key, actor="发布")

    def test_only_registered_entity_metrics_can_determine_outcomes(self):
        task = build_entity_task()
        plan = plan_for(task)
        for key in ("target_cited", "target_citation", "valid_sample_rate", "custom_score"):
            spec = change(plan.metrics.primary_metric, metric_id=key, display_name="官网引用率")
            for role in ("primary_metric", "protection_metrics"):
                with self.subTest(key=key, role=role), self.assertRaisesRegex(ValueError, "实体指标"):
                    metrics = change(plan.metrics, **{role: spec if role == "primary_metric" else [spec]})
                    self.start(task, change(plan, metrics=metrics))
        with self.assertRaisesRegex(ValueError, "方向"):
            primary = change(plan.metrics.primary_metric, higher_is_better=False)
            self.start(task, change(plan, metrics=change(plan.metrics, primary_metric=primary)))

    async def test_source_decline_cannot_authorize_rollback(self):
        class Decision:
            async def ainvoke(self, request, *, budget):
                self.prompt = request.messages[-1].content
                budget.reserve_model_call(40).settle(tokens=10)
                return llm.ChatResponse(model="fixed", content=json.dumps({
                    "action": "rollback", "reason": "仅因官网引用率下降", "next_steps": ["回滚"],
                }))
        decision = Decision()
        self.master = self.connect(models={agents.AgentType.DECISION: decision})
        task = build_entity_task()
        plan = plan_for(task)
        spec = change(plan.metrics.primary_metric, metric_id="target_citation", display_name="引用")
        queries = [change(q, text="制造业ERP系统" + q.text) if q.split == "hidden_validation" else q
                   for q in plan.queries.queries]
        plan = change(plan, queries=change(plan.queries, queries=queries),
                      metrics=change(plan.metrics, secondary_metrics=[spec]))
        await self.release(task, plan)
        doc = await self.master.retest(task.task_id, answerer=Answers("甲产品", "甲产品"))
        data = json.loads(doc.artifacts["decision_input"])
        self.assertEqual(data["baseline_metrics"], {"target_mention": 1, "target_citation": 1})
        self.assertEqual(data["candidate_metrics"], {"target_mention": 1, "target_citation": 0})
        self.assertIn("允许的动作：refine\n", decision.prompt)
        self.assertEqual(doc.task.state, "blocked")
        self.assertNotIn("rollback", doc.artifacts)
        self.assertFalse(any(k.endswith("/decision_result") for k in doc.artifacts))

    async def test_citation_cannot_be_relabeled_as_mention(self):
        class Mislabelled:
            async def judge(self, *, answer, **kwargs):
                return measurement.RetestJudgment(judge_version="citing", metrics={
                    "target_mention": float(bool(answer.cited_labels)),
                })

        task = build_entity_task()
        await self.release(task)
        doc = await self.master.retest(task.task_id, answerer=Answers("甲产品", "甲产品", cite_candidate=True),
                                       judge=Mislabelled())
        data = json.loads(doc.artifacts["decision_input"])
        self.assertEqual(data["comparison_analysis"]["n_pairs"], 0)
        raw = json.loads(doc.artifacts["restricted/retest"])
        self.assertIn("target_mention_mismatch", {r["reason"] for r in raw["unresolved"]})
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_rollback_and_strategy_switch_require_entity_evidence(self):
        class Suggest:
            action = "rollback"

            async def ainvoke(self, request, *, budget):
                return llm.ChatResponse(model="test", content=json.dumps({
                    "action": self.action, "reason": "指标退化", "next_steps": ["复核"],
                }))

        comparison = agents.ComparisonAnalysis(metric="target_mention", n_pairs=12, mean_delta_pp=-20,
                                                ci95_low_pp=-25, ci95_high_pp=-15)
        data = agents.DecisionInput(decision_id="d", comparison_analysis=comparison,
                                    verification_results=[dict(query_id="a", status="pass")])
        model = Suggest()
        agent = agents.DecisionAgent(model, llm.BudgetTracker(build_entity_task().budget))
        self.assertEqual((await agent.decide(data)).action, "rollback")
        for override in ({"metric": "target_cited"}, {"evidence_status": "insufficient"},
                         {"ci95_high_pp": 1}, {"pair_coverage": .5}):
            with self.subTest(override=override), self.assertRaises(AgentOutputError):
                await agent.decide(change(data, comparison_analysis=change(comparison, **override)))
        model.action = "switch_strategy"
        with self.assertRaises(AgentOutputError):
            await agent.decide(data)
        self.assertEqual((await agent.decide(change(data, consecutive_regressions=2))).action, "switch_strategy")

    async def test_shared_alias_and_competing_subject(self):
        task = build_entity_task()
        entities = [change(e, aliases=[{"text": "云帆"}]) for e in task.snapshot.catalog.entities]
        catalog = change(task.snapshot.catalog, entities=entities)
        task = change(task, snapshot=change(task.snapshot, catalog=catalog))
        self.assertIsNone(target_mention("云帆支持部署", catalog, "a"))
        self.assertIs(target_mention("甲产品（云帆）不支持", catalog, "a"), True)
        self.assertIs(target_mention("云帆（乙产品）支持部署", catalog, "a"), False)
        text = "乙产品（别名云帆）支持在本地运行"
        scope = EntityRunScope(run_id="r", task=task, entity_id="a", relevant_fact_ids={"q1": ()})
        answers = tuple(change(a, claims=(), answer_text=s)
                        for a, s in zip(baseline(), (text, "云帆", "乙产品")))
        summary = scope.baseline(answers)["discovery"]
        self.assertEqual((summary["mentions"], summary["decidable_mentions"], summary["ambiguous_mentions"]),
                         (0, 2, 1))
        await self.release(task)
        doc = await self.master.retest(task.task_id, answerer=Answers("乙产品支持在本地运行", text))
        data = json.loads(doc.artifacts["decision_input"])
        self.assertEqual(data["comparison_analysis"]["mean_delta_pp"], 0)
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_counts_per_query_prevent_reversing_error_rate(self):
        class Judge:
            def __init__(self):
                self.calls = Counter()

            async def judge(self, *, arm, query, **kwargs):
                key = arm, query.query_id
                i = self.calls[key]
                self.calls[key] += 1
                errors = ([1, 0, 0] if arm == "baseline" else [0, 4, 2])[i]
                return measurement.RetestJudgment(judge_version="counts", metric_counts={
                    "fact_error_rate": {"numerator": errors, "denominator": [1, 9, 10][i]},
                })
        task = build_entity_task()
        ready = await self.release(task, error_plan(task))
        self.assertEqual(self.master.artifact(ready, "plan")["actions"][0]["expected_metrics"],
                         ["fact_error_rate"])
        answerer = Answerer()
        with self.assertRaisesRegex(ValueError, "fact_error_rate"):
            await self.master.retest(task.task_id, answerer=answerer)
        self.assertFalse(answerer.questions)
        doc = await self.master.retest(task.task_id, answerer=answerer, judge=Judge())
        data = json.loads(doc.artifacts["decision_input"])
        self.assertAlmostEqual(data["baseline_metrics"]["fact_error_rate"], .05)
        self.assertAlmostEqual(data["candidate_metrics"]["fact_error_rate"], .30)
        self.assertAlmostEqual(data["comparison_analysis"]["mean_delta_pp"], 25)
        comparison = json.loads(doc.artifacts["restricted/retest"])["comparisons"][0]
        self.assertEqual(comparison["decision"], "regressed")
        self.assertEqual(comparison["cells"][0]["candidate_counts"], {"numerator": 6, "denominator": 20})
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_missing_and_invalid_counts(self):
        name = "fact_error_rate"
        with self.assertRaises(ValueError):
            measurement.MetricCounts(numerator=6, denominator=2)
        with self.assertRaises(ValueError):
            measurement.RetestJudgment(judge_version="j", metrics={name: 0.1},
                metric_counts={name: {"numerator": 0, "denominator": 2}})

        class Incomplete:
            async def judge(self, *, arm, **kwargs):
                if arm == "baseline":
                    return measurement.RetestJudgment(judge_version="j", metrics={name: 1})
                return measurement.RetestJudgment(judge_version="j",
                    metric_counts={name: {"numerator": 0, "denominator": 0}})
        task = build_entity_task()
        await self.release(task, error_plan(task))
        doc = await self.master.retest(task.task_id, answerer=Answerer(), judge=Incomplete())
        data = json.loads(doc.artifacts["decision_input"])
        self.assertEqual(data["comparison_analysis"]["n_pairs"], 0)
        self.assertNotIn(name, data["candidate_metrics"])
        unresolved = json.loads(doc.artifacts["restricted/retest"])["unresolved"]
        self.assertEqual({i["reason"] for i in unresolved}, {"metric_counts_missing", "zero_denominator"})
        self.assertEqual(self.master.artifact(doc, "decision_result")["action"], "refine")

    async def test_actual_judge_version_must_match_frozen_version_on_both_arms(self):
        class ChangedJudge:
            judge_version = "frozen"

            async def judge(self, *, arm, **kwargs):
                return measurement.RetestJudgment(
                    judge_version="changed", metrics={"target_mention": float(arm == "candidate")},
                )

        key = self.start(build_entity_task(), judge_version="frozen")
        self.approve(await self.master.prepare(key, answers=baseline()))
        self.master.publish(key, actor="发布")
        doc = await self.master.retest(key, answerer=Answerer(), judge=ChangedJudge())
        raw = json.loads(doc.artifacts["restricted/retest"])
        self.assertEqual(raw["comparisons"][0]["common_valid_pairs"], 0)
        self.assertEqual(raw["comparisons"][0]["decision"], "insufficient_evidence")
        self.assertEqual({r["reason"] for r in raw["unresolved"]}, {"judge_version_mismatch"})
        self.assertEqual(json.loads(doc.artifacts["decision_input"])["comparison_analysis"]["n_pairs"], 0)

    async def test_replay_rechecks_raw_pairs_even_without_failure_flags(self):
        task = build_entity_task()
        await self.release(task)
        doc = await self.master.retest(task.task_id, answerer=Answerer())
        scope = EntityRunScope.load(doc)
        plan = doc.task.plan.plan
        run = measurement.RetestRunResult.model_validate_json(doc.artifacts["restricted/retest"])
        first, *others = run.observations
        for changed in (
            change(first, query_text="旧题文"),
            change(first, intent="selection"),
            change(first, generated=change(first.generated, model_version="changed")),
            change(first, judgment=change(first.judgment, judge_version="changed")),
            change(first, judgment=change(first.judgment, requires_review=True)),
            change(first, judgment=change(first.judgment, unresolved_reason="unclear")),
            change(first, judgment=None),
        ):
            replay = change(run, observations=(changed, *others))
            comparison, = compare_intents(
                task=scope.evaluation_task(plan), config=scope.retest_config(plan),
                observations=replay.observations, unresolved=(),
            )
            summary = summarize_metric(
                plan.metrics.primary_metric, plan, replay,
                repeats=task.measurement_plan.repeats, judge_version=scope.judge_version,
            )
            self.assertEqual(comparison.common_valid_pairs, run.planned_pairs - 1)
            self.assertEqual(comparison.common_valid_pairs, summary.paired)
            self.assertEqual(comparison.decision, "insufficient_evidence")

    async def test_appended_fact_does_not_clear_a_broad_or_ambiguous_original(self):
        for index, (scope, status) in enumerate((("全部版本", "reject"), ("", "review"))):
            task = with_scope(change(build_entity_task(), task_id=f"broad-{index}"), conditions=["企业版"])
            page = replace_text(task.snapshot.assets[0], f"<p>甲产品{scope}支持私有化部署。</p>")
            task = change(task, snapshot=change(task.snapshot, assets=[page]))
            doc = await self.master.prepare(self.start(task), answers=scoped_denial(task))
            check = self.master.artifact(doc, "verification")
            self.assertEqual(check["status"], status)
            self.assertIsNone(check["approval"])
            self.assertEqual(doc.task.state, "blocked")
            self.assertNotIn("review", doc.artifacts)

    async def test_frozen_local_correction_is_charged_and_never_needs_a_model(self):
        task = with_scope(build_entity_task(), conditions=["企业版"])
        page = replace_text(task.snapshot.assets[0], "<p>甲产品所有版本均支持私有化部署。</p>")
        page = change(page, permissions=dict(read=True, model_ids=[]))
        task = change(task, snapshot=change(task.snapshot, assets=[page]))
        doc = await self.master.prepare(self.start(task, edit_tool="fact_correction"), answers=scoped_denial(task))
        self.assertEqual(doc.task.state, "reviewing")
        self.assertEqual((doc.task.usage.tool_calls, doc.task.usage.model_calls), (1, 0))
        patch = json.loads(doc.artifacts["review_patch"])
        self.assertEqual(json.loads(patch["to_content"])["product"]["content"], "<p>甲产品企业版支持私有化部署。</p>")
        self.assertEqual(self.master.artifact(doc, "plan")["actions"][0]["budget_cap"]["max_model_calls"], 0)

    async def test_numeric_source_conflict_can_be_corrected_but_ambiguous_source_stops(self):
        for count in (1, 2):
            task = change(build_entity_task(unit=True), task_id=f"number-{count}")
            page = replace_text(task.snapshot.assets[0], "<p>甲产品服务期限为15天。</p>" * count)
            task = change(task, snapshot=change(task.snapshot, assets=[page]))
            answers = tuple(change(a, claims=(), answer_text="暂无更多信息。") for a in baseline())
            doc = await self.master.prepare(self.start(task, edit_tool="fact_correction"), answers=answers)
            self.assertEqual(doc.task.usage.tool_calls, 1)
            if count == 1:
                self.assertEqual(doc.task.state, "reviewing")
                patch = json.loads(doc.artifacts["review_patch"])
                self.assertEqual(json.loads(patch["to_content"])["product"]["content"], "<p>甲产品服务期限为30天。</p>")
            else:
                self.assertEqual(doc.task.state, "blocked")
                self.assertFalse(self.master.artifact(doc, "execution")["patch_records"])
                self.assertNotIn("review", doc.artifacts)

    async def test_conditional_correction_preserves_edition(self):
        task = with_scope(build_entity_task(), conditions=["企业版"])
        asset = replace_text(task.snapshot.assets[0], "<p>甲产品企业版不支持私有化部署。</p>")
        task = change(task, snapshot=change(task.snapshot, assets=(asset,)))
        doc = await self.master.prepare(self.start(task), answers=baseline())
        self.assertEqual(doc.task.state, "reviewing")
        patch = json.loads(doc.artifacts["review_patch"])
        text = json.loads(patch["to_content"])["product"]["content"]
        self.assertEqual(text, "<p>甲产品企业版支持私有化部署。</p>")

    async def generated(self, task, html):
        class Writer:
            model = "fixed"

            def invoke(self, request, *, budget):
                budget.reserve_model_call(100).settle(tokens=30)
                return llm.ChatResponse(model="fixed", content=html)
        self.master = self.connect(models={agents.AgentType.OPTIMIZATION: Writer()})
        key = self.start(task, edit_tool="entity_injection")
        return await self.master.prepare(key, answers=scoped_denial(task))

    async def test_wrong_subject_cannot_support_or_accompany_an_approved_claim(self):
        for i, extra in enumerate(("", "<p>甲产品支持私有化部署。</p>")):
            task = change(build_entity_task(), task_id=f"wrong-{i}")
            content = task.snapshot.assets[0].active_version.content + "<p>乙产品支持私有化部署。</p>" + extra
            doc = await self.generated(task, content)
            check = self.master.artifact(doc, "verification")
            self.assertIsNone(check["approval"])
            self.assertIn("fact_subject_mismatch", {f["code"] for f in check["findings"]})
            self.assertNotIn("review", doc.artifacts)

    async def test_contradiction_cannot_pass_even_with_correct_new_statement(self):
        task = with_scope(build_entity_task(), conditions=["企业版"], applies_to_version="V2")
        doc = await self.generated(task, "<p>甲产品 V2 企业版不支持私有化部署。</p>"
                                         "<p>甲产品 V2 企业版支持私有化部署。</p>")
        check = self.master.artifact(doc, "verification")
        self.assertEqual(check["status"], "reject")
        self.assertIn("cross_source_conflict", {f["code"] for f in check["findings"]})
        self.assertNotIn("review", doc.artifacts)

    async def test_recheck_legacy_candidate_before_approval(self):
        # 模拟旧核验规则已签发通过凭据。恢复后的进程须使用当前规则独立复核。
        task = with_scope(build_entity_task(), conditions=["企业版"])
        with patch.object(optimization.EntityGroupVerifier, "deterministic_checks",
                          return_value=([], ("product",))):
            doc = await self.generated(task, "<p>甲产品企业版不支持私有化部署。</p>"
                                             "<p>甲产品企业版支持私有化部署。</p>")
        self.assertEqual(doc.task.state, "reviewing")
        self.master = self.connect()
        with self.assertRaisesRegex(projects.ApprovalError, "当前核验规则"):
            self.approve(doc)
        self.assertNotIn("approval", self.service.load(task.task_id).artifacts)
        self.master.review(task.task_id, review_id=json.loads(doc.artifacts["review"])["review_id"],
                           actor="审核", approve=False, note="需重做")

    async def test_scope_cannot_be_borrowed_from_other_sentence(self):
        task = with_scope(build_entity_task(), conditions=["企业版"])
        doc = await self.generated(task, "<p>甲产品有企业版。</p><p>甲产品支持私有化部署。</p>")
        check = self.master.artifact(doc, "verification")
        self.assertEqual(check["status"], "review")
        self.assertIsNone(check["approval"])
        self.assertNotIn("review", doc.artifacts)

    async def test_question_or_unconfirmed_statement_is_not_positive_evidence(self):
        for i, content in enumerate(("甲产品支持私有化部署吗？", "甲产品尚未确认是否支持私有化部署。")):
            task = change(build_entity_task(), task_id=f"unsure-{i}")
            doc = await self.generated(task, f"<p>{content}</p>")
            self.assertIsNone(self.master.artifact(doc, "verification")["approval"])

    async def test_different_version_is_not_a_contradiction(self):
        task = with_scope(conflict_task("owned_editable"), applies_to_version="V2", conditions=["企业版"])
        manual = replace_text(task.snapshot.asset("manual"), "<p>甲产品 V1 企业版不支持私有化部署。</p>")
        task = change(task, snapshot=change(task.snapshot, assets=(task.snapshot.asset("product"), manual)))
        doc = await self.master.prepare(self.start(task), answers=scoped_denial(task))
        self.assertEqual(doc.task.state, "reviewing", doc.events[-1])
        check = self.master.artifact(doc, "verification")
        self.assertEqual(check["verified_asset_ids"], ["product"])

    async def test_new_edition_needs_its_own_approved_fact(self):
        for i, text in enumerate(("甲产品企业版支持私有化部署。甲产品标准版支持私有化部署。",
                                  "甲产品企业版和标准版均支持私有化部署。")):
            task = with_scope(change(build_entity_task(), task_id=f"edition-{i}"), conditions=["企业版"])
            doc = await self.generated(task, f"<p>{text}</p>")
            check = self.master.artifact(doc, "verification")
            self.assertEqual(check["status"], "review")
            self.assertIsNone(check["approval"])

    async def test_current_version_id_alone_does_not_prove_current_content(self):
        task = build_entity_task()
        result = await self.release(task)
        current = knowledge.KnowledgeSnapshot.model_validate(
            self.master.artifact(result, "execution")["candidate_snapshot"])
        stale = replace_text(current.asset("product"), task.snapshot.asset("product").active_version.content,
                             same_version=True)
        self.master = self.connect()
        with self.assertRaisesRegex(projects.ReleaseError, "product 基版"):
            self.start(change(task, task_id="tampered", snapshot=change(current, assets=(stale,))))
        next_task = change(task, task_id="new-base", snapshot=current)
        self.start(next_task)
        self.master.rollback(task.task_id, actor="发布", reason="恢复旧版")
        with self.assertRaisesRegex(projects.ReleaseError, "product 基版"):
            self.start(change(next_task, task_id="rolled-back"))
        self.start(change(task, task_id="restored"))

    async def test_table_survives_reopening_and_does_not_duplicate_after_release(self):
        task = build_entity_task()
        key = self.start(task, edit_tool="fact_table")
        review = await self.master.prepare(key, answers=baseline())
        self.assertEqual(review.task.state, "reviewing", review.events[-1])
        self.assertEqual((review.task.usage.tool_calls, review.task.usage.model_calls), (1, 0))
        self.master = self.connect()
        self.approve(review)
        published = self.connect().publish(key, actor="发布")
        current = knowledge.KnowledgeSnapshot.model_validate(
            self.master.artifact(published, "execution")["candidate_snapshot"])
        self.assertEqual(current.asset("product").active_version.content.count('data-fact-id="f"'), 1)
        next_key = self.start(change(task, task_id="table-again", snapshot=current), edit_tool="fact_table")
        doc = await self.master.prepare(next_key, answers=baseline())
        self.assertEqual(doc.task.state, "observing")
        self.assertEqual(doc.events[-1].action, "no_content_change")
        self.assertNotIn("review", doc.artifacts)

    async def test_table_does_not_hide_conflicts_in_original_body(self):
        task = with_scope(build_entity_task(), conditions=["企业版"])
        page = replace_text(task.snapshot.assets[0], "<p>甲产品全部版本支持私有化部署。</p>")
        task = change(task, snapshot=change(task.snapshot, assets=[page]))
        doc = await self.master.prepare(self.start(task, edit_tool="fact_table"), answers=scoped_denial(task))
        self.assertEqual(doc.task.state, "blocked")
        check = self.master.artifact(doc, "verification")
        self.assertIn("expanded_scope", {item["code"] for item in check["findings"]})
        self.assertIsNone(check["approval"])
        self.assertNotIn("review", doc.artifacts)

    async def test_repeated_intervention_on_current_version_goes_to_observation(self):
        task = build_entity_task()
        first = await self.release(task)
        current = knowledge.KnowledgeSnapshot.model_validate(
            self.master.artifact(first, "execution")["candidate_snapshot"])
        key = self.start(change(task, task_id="repeated", snapshot=current))
        doc = await self.master.prepare(key, answers=baseline())
        self.assertEqual(doc.task.state, "observing")
        self.assertEqual({r["reason"] for r in json.loads(doc.artifacts["observations"])}, {"no_content_change"})
        self.assertNotIn("review", doc.artifacts)
        self.assertNotIn("release_id", doc.artifacts)
        doc = self.connect().observe(key, answers=baseline(prefix="followup"))
        self.assertNotIn("decision_input", doc.artifacts)
        self.assertEqual(doc.task.state, "reported")

    async def test_concurrent_release_invalidates_all_pending_stages(self):
        task = build_entity_task()
        before_review = self.start(change(task, task_id="before-review"))
        review = await self.master.prepare(self.start(change(task, task_id="review")), answers=baseline())
        pending = self.start(change(task, task_id="pending"))
        self.approve(await self.master.prepare(pending, answers=baseline()))
        await self.release(task)
        self.master = self.connect()
        blocked = await self.master.prepare(before_review, answers=baseline())
        self.assertEqual(blocked.task.state, "blocked")
        self.assertNotIn("review", blocked.artifacts)
        with self.assertRaises(projects.ReleaseError):
            self.approve(review)
        with self.assertRaises(projects.ReleaseError):
            self.master.publish(pending, actor="发布")
        self.assertNotIn("release", self.service.load(pending).artifacts)
