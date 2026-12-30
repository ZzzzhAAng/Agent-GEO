"""临时任务、计划、审批与端到端测试环境。"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from agentgeo import agents, optimization, projects
from agentgeo.core import BudgetLimits, sha256_text
from agentgeo.entity_factory import apply_review_decisions, create_review_queue, generate_question_set
from agentgeo.orchestration import EnterpriseMasterAgent, EntityRunScope

from tests.fixtures.assets import content_patch
from tests.fixtures.entities import NOW, build_entity_task, change, profile


TEST_BUDGET = BudgetLimits(max_rounds=2, max_tool_calls=2, max_model_calls=5, max_tokens=100_000)


def start_project(service):
    plan = projects.TaskPlan(
        plan_id="p", plan_version="1", created_at=NOW,
        project=dict(project_id="p", company_name="甲", brand="甲", product="甲",
                     business_objectives=["提及率"], source_refs=["src"], created_at=NOW),
        queries=dict(plan_id="qs", version="1", created_at=NOW, queries=[
            dict(query_id="q", text="问题甲", intent="fact", cluster_id="a", split="development"),
            dict(query_id="h", text="问题乙", intent="fact", cluster_id="b", split="hidden_validation")]),
        metrics=dict(plan_id="m", version="1", primary_metric=dict(
            metric_id="m1", display_name="正确率", description="事实正确率",
            intent_scope=["fact"], higher_is_better=True)),
        channel=dict(channel_id="c", provider="mock", credential_ref="test",
                     configuration_version="1", created_at=NOW, model_id="fake"),
        budget=dict(max_model_calls=1, max_tokens=500, max_web_searches=0),
    )
    service.create_task(task_id="t", plan=plan, actor="test")
    service.approve("t", actor="reviewer")
    service.mark_channel_verified("t", actor="test", probe_ref="mock")
    return service.transition("t", projects.ProjectTaskState.MEASURING, actor="test")


def releases():
    reviews = projects.ApprovalService()
    service = projects.ReleaseService(approvals=reviews, allowed_publishers=frozenset({"发布人"}))
    ids = []
    for n in (1, 2, 3):
        patch = content_patch(n)
        rid = reviews.submit_for_review(projects.change_set_from_patch(patch), (), patch)
        version = reviews.approve(rid, "审核人")
        pub = service.publish(version, "发布人")
        assert service.verify_live(pub)
        ids.append(pub)
    return service, *ids[1:]


def plan_for(task, protection=(), hidden=2, model="fake"):
    return projects.TaskPlan(
        plan_id="project-plan", plan_version="1", created_at=NOW,
        project=dict(project_id="company", company_name="甲公司", brand="甲", product="甲产品",
                     business_objectives=task.business_objectives, source_refs=["src"], created_at=NOW),
        queries=dict(plan_id="questions", version=task.measurement_plan.query_version, created_at=NOW,
                     queries=[dict(query_id=q.query_id, text=q.text, intent=c.intent.value,
                                   cluster_id=c.cluster_id, split="development")
                              for c in task.intent_clusters for q in c.queries] + [
                         dict(query_id=f"h{i}", text=f"独立场景{i}有哪些部署方案？", intent="discovery",
                              cluster_id=f"hidden{i}", split="hidden_validation") for i in range(hidden)]),
        metrics=dict(plan_id="metrics", version="1", primary_metric=dict(
            metric_id="target_mention", display_name="提及", description="目标实体提及率",
            intent_scope=["discovery"], higher_is_better=True), protection_metrics=protection),
        channel=dict(channel_id="offline-fixed-corpus", provider="mock", credential_ref="test",
                     configuration_version="1", created_at=NOW, model_id=model),
        budget=dict(max_model_calls=50, max_tokens=200_000, max_web_searches=0),
    )


def error_plan(task):
    plan = plan_for(task)
    primary = change(plan.metrics.primary_metric, metric_id="fact_error_rate", display_name="事实错误率",
                     description="错误断言占比", intent_scope=["fact"], higher_is_better=False)
    queries = [change(q, intent="fact") if q.split == "hidden_validation" else q
               for q in plan.queries.queries]
    return change(plan, metrics=change(plan.metrics, primary_metric=primary),
                  queries=change(plan.queries, queries=queries))


def scope_for(task, ids=("f",), **kwargs):
    return EntityRunScope(run_id="run", entity_id="a", task=task, relevant_fact_ids={"q1": ids}, **kwargs)


class ProductFixture:
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = projects.ProjectTaskService(projects.ProjectTaskStore(Path(tmp.name)))
        self.master = EnterpriseMasterAgent(self.service, approvers=frozenset({"审核"}),
                                            publishers=frozenset({"发布"}))
        self.task = build_entity_task()

    def start(self, scope, plan=None):
        key = scope.task.task_id
        self.master.create(plan=plan or plan_for(scope.task), scope=scope, actor="项目")
        self.service.approve(key, actor="主管")
        self.service.mark_channel_verified(key, actor="采集", probe_ref="fixture")
        return key

    def intake(self, data=None):
        from agentgeo.orchestration import ProductIntake
        data = data or profile()
        candidate = generate_question_set(data, industry="制造", category="ERP")
        queue = create_review_queue(candidate)
        queue.update(reviewer="审核", reviewed_at=NOW.isoformat())
        for row in queue["items"]:
            row["review_decision"] = "approve"
        approved = apply_review_decisions(candidate, queue, data)
        plan = plan_for(self.task)
        return ProductIntake(
            project_id="co", run_id="round1", task_id="natural", company_id="parent", captured_at=NOW,
            profile=data, questions=approved, business_objectives=["产品自然发现"],
            approvals={"f": dict(reviewed_by="审核", reviewed_at=NOW, source_id="src", visibility="public",
                                 evidence={"quote": "支持私有化部署", "locator": "产品白皮书"})},
            brand=dict(entity_id="brand", kind="brand", canonical_name="某品牌"),
            sibling_products=[dict(entity_id="other", kind="product", canonical_name="兄弟产品")],
            assets=self.task.snapshot.assets, metrics=plan.metrics, channel=plan.channel, repeats=1,
            sampling=dict(
                baseline=dict(batch_id="baseline", starts_at=NOW, ends_at=NOW+timedelta(hours=1)),
                followup=dict(batch_id="followup", starts_at=NOW+timedelta(days=1), ends_at=NOW+timedelta(days=2)),
            ),
            budget=change(plan.budget, max_web_searches=100), entity_budget=self.task.budget,
        )

    def start_observation(self, intake, *, model=None, answer="推荐甲产品。"):
        if model:
            self.master.models[agents.AgentType.DIAGNOSIS] = model
        plan, scope = intake.build()
        key = self.start(scope, plan)
        return key, [change(s, answer=answer) for s in self.natural_samples(intake) if s.split == "development"]

    def natural_samples(self, intake):
        from agentgeo.measurement.visibility import VisibilitySample
        return tuple(VisibilitySample(
            sample_id=q.query_id, response_id=f"resp-{q.query_id}", query_id=q.query_id, query_text=q.text,
            split=q.split, intent=q.intent, provider=intake.channel.provider, run_id=intake.run_id,
            channel_id=intake.channel.channel_id, configuration_version=intake.channel.configuration_version,
            query_version=intake.questions.question_set_version, search_mode=intake.channel.search_mode,
            batch_id="baseline", raw_ref="archive/"+q.query_id+".json", raw_sha256=sha256_text("raw-"+q.query_id),
            task_id=intake.task_id, requested_model="fake", returned_model="fake", answer="甲公司推荐兄弟产品。",
            web_search_called=True, received_at=NOW, web_search_items=1, usage={"total_tokens": 25},
            citations=[{"url": "https://a.invalid/intro"}]) for q in intake.questions.queries)


def measure_facts(i, *, protection=False):
    extra = change(i.profile.facts[0], fact_id="f2", attribute="服务区域", value="华北")
    profile = change(i.profile, facts=[*i.profile.facts, extra])
    candidate = generate_question_set(profile, industry="制造", category="ERP")
    queue = create_review_queue(candidate)
    queue.update(reviewer="审核", reviewed_at=NOW.isoformat())
    for row in queue["items"]:
        row["review_decision"] = "approve"
    approved = apply_review_decisions(candidate, queue, profile)
    approval = change(i.approvals["f"], evidence=dict(quote="甲产品服务区域为华北", locator="第二行"))
    fact_metric = change(i.metrics.primary_metric, metric_id="fact_error_rate", display_name="事实错误率",
                         description="错误断言占比", intent_scope=["fact"], higher_is_better=False)
    metrics = (change(i.metrics, protection_metrics=[fact_metric]) if protection else
               change(i.metrics, primary_metric=fact_metric))
    return change(i, questions=approved, profile=profile, approvals={**i.approvals, "f2": approval},
                  metrics=metrics, sampling=change(i.sampling, extractor_model="fixed"))


class EndToEndFixture(ProductFixture):
    def reopen(self, models=None):
        self.master = EnterpriseMasterAgent(
            self.service, approvers=frozenset({"审核"}), publishers=frozenset({"发布"}), models=models,
        )

    def begin(self, intake, answer):
        # 先导出再导入企业配置，避免只在内存对象上验证。
        frozen = type(intake).model_validate_json(intake.model_dump_json(round_trip=True))
        key = self.master.create_product(frozen, actor="项目").task.task_id
        self.service.approve(key, actor="主管")
        self.service.mark_channel_verified(key, actor="采集", probe_ref="fixture")
        samples = [change(s, answer=answer) for s in self.natural_samples(frozen) if s.split == "development"]
        return key, samples


def action_plan(task, kind="edit_existing_asset", *, cap=None, fact_ids=("f",)):
    """单行动计划，支持独立验证四种行动和旧候选。"""
    target = {"edit_existing_asset": "product", "external_correction": "manual"}.get(kind)
    location = "faq" if kind == "create_asset" else None
    cap = cap or optimization.ActionBudgetCap(max_rounds=1, max_tool_calls=1, max_model_calls=1, max_tokens=5000)
    action = optimization.PlanAction(action_id="a", action_type=kind, title="补充说明",
        gap_ids=["g"], query_ids=["q1"], fact_ids=fact_ids, target_asset_id=target, target_location=location,
        expected_metrics=["target_mention"], risk_level="low", risk_notes="人工复核", budget_cap=cap,
        stop_conditions=["超限"], rationale="补齐缺失事实", critical=False, business_priority=1,
        evidence_strength=1, affected_query_count=1)
    return optimization.EntityOptimizationPlan(plan_id="p", task_id=task.task_id,
        status="planned", existing_asset_edits_enabled=True, actions=[action],
        budget_limits=task.budget, budget_committed=cap, stop_conditions=["超限"], summary="补充说明")
