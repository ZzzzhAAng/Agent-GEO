"""一次企业运行的不可变范围，单独构造给独立评估使用的留出题视图。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from agentgeo.agents import DecisionThresholds
from agentgeo.core import ContractModel, QueryItem, sha256_text
from agentgeo.core.protocols import EditPolicy, EntityEditTool
from agentgeo.knowledge import EntityAction, EntityKind, EntityOptimizationTask, IntentCluster, IntentType
from agentgeo.knowledge.resolution import target_mention
from agentgeo.measurement import ObservedAnswer, RetestConfig, RetestMetricSpec
from agentgeo.measurement.evidence.fact_binding import validate_product_evidence
from agentgeo.measurement.metrics.natural import NaturalMetrics
from agentgeo.measurement.metrics.policy import METRICS, NATURAL_METRICS, NATURAL_JUDGE_VERSION, is_entity_metric
from agentgeo.measurement.sampling import SamplingPlan
from agentgeo.projects import MetricPlan, TaskDocument, TaskPlan, TaskTransitionError


class EntityRunScope(ContractModel):
    run_id: str = Field(pattern=r"^[a-zA-Z0-9._-]+$")
    entity_id: str = Field(min_length=1)
    task: EntityOptimizationTask
    relevant_fact_ids: dict[str, tuple[str, ...]]
    measurement_mode: Literal["sandbox", "natural"] = "sandbox"
    sampling: SamplingPlan | None = None
    min_valid_rate: float = Field(default=0.95, gt=0, le=1)
    min_decidable_rate: float = Field(default=0.95, gt=0, le=1)
    min_valid_per_query: int = Field(default=1, ge=1)
    edit_tool: EditPolicy = "approved_fact_insertion"
    thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)
    deadline: datetime | None = None
    judge_version: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_entity(self) -> Self:
        if self.deadline and not self.deadline.tzinfo:
            raise ValueError("截止时间必须有时区")
        if self.task.snapshot.entity(self.entity_id).kind != EntityKind.PRODUCT:
            raise ValueError("本期主目标必须为产品")
        if self.measurement_mode == "natural" and self.sampling:
            if self.sampling.purpose == "historical_replay" and self.task.allowed_actions != {EntityAction.OBSERVE}:
                raise ValueError("历史回放只能用于只读观察")
            if self.sampling.baseline and self.sampling.baseline.starts_at < self.task.snapshot.captured_at:
                raise ValueError("正式基线不能早于冻结快照")
        elif self.sampling is not None:
            raise ValueError("沙箱不能绑定自然采样计划")
        if self.min_valid_per_query > self.task.measurement_plan.repeats:
            raise ValueError("每题最低有效数超过冻结的重复次数")
        eligible = {
            f.fact_id for f in self.task.facts_for_generation() if f.entity_id == self.entity_id
        }
        ids = {q.query_id for cluster in self.task.intent_clusters for q in cluster.queries}
        if set(self.relevant_fact_ids) != ids:
            raise ValueError("必须按开发题逐题声明事实范围")
        for keys in self.relevant_fact_ids.values():
            if len(keys) != len(set(keys)) or not set(keys) <= eligible:
                raise ValueError("关联事实重复、跨实体或未批准公开")
        for key in self.task.authorized_asset_ids:
            if self.entity_id not in self.task.snapshot.asset(key).subject_entity_ids:
                raise ValueError("授权资产必须属于本轮目标实体")
        return self

    def edit_permissions(self, plan: TaskPlan) -> frozenset[EntityEditTool]:
        """自动选择需要两层显式授权。历史计划只有固定工具时沿用单项许可。"""
        project = plan.project.allowed_edit_tools
        task = self.task.allowed_edit_tools
        if self.edit_tool == "auto":
            if project is None or task is None:
                raise ValueError("自动选择须分别冻结项目和任务的编辑工具许可")
            return frozenset(project).intersection(task)
        if any(grant is not None and self.edit_tool not in grant for grant in (project, task)):
            raise ValueError("指定编辑工具超出项目或任务授权")
        return frozenset({self.edit_tool})

    def validate_plan(self, plan: TaskPlan) -> None:
        if EntityAction.EDIT_EXISTING_ASSET in self.task.allowed_actions:
            self.edit_permissions(plan)
        if "/" in plan.project.project_id:
            raise ValueError("项目 ID 不能包含路径分隔符")
        if self.measurement_mode == "natural":
            # 允许回读旧档案。旧计划不能跳过新的观测准入条件继续采样。
            if self.sampling is None:
                raise ValueError("请选择正式采样计划或显式历史回放")
            validate_product_evidence(self.task.snapshot, self.entity_id)
        project = plan.project
        catalog = self.task.snapshot.catalog
        target = catalog.entity(self.entity_id)
        if (project.product_entity_id not in (None, self.entity_id)
                or not target.matches(project.product)
                or (not project.product_entity_id and len(catalog.resolve_alias(project.product)) != 1)):
            raise ValueError("项目产品名称或 ID 与目标产品不一致")
        if any(not target.matches(name) for name in project.aliases):
            raise ValueError("项目别名须属于冻结的目标产品")
        providers = {r.source_id for r in catalog.relations
                     if r.relation_type == "offers_product" and r.target_id == self.entity_id}
        brands = {key for key in providers if catalog.entity(key).kind == "brand"}
        owners = (providers - brands) | {
            r.source_id for r in catalog.relations if r.relation_type == "owns_brand" and r.target_id in brands
        }
        if (self.measurement_mode == "natural" or any(e.kind == "company" for e in catalog.entities)) and not any(
            catalog.entity(key).matches(project.company_name) for key in owners
        ):
            raise ValueError("所属公司与冻结的产品归属不一致")
        if brands and not any(catalog.entity(key).matches(project.brand) for key in brands):
            raise ValueError("品牌与冻结的产品归属不一致")
        eligible = {f.fact_id for f in self.task.facts_for_generation() if f.entity_id == self.entity_id}
        host = (urlsplit(project.website_url or "").hostname or "").removeprefix("www.")
        for q in plan.queries.queries:
            if (not set(q.relevant_fact_ids) <= eligible
                    or len(set(q.relevant_fact_ids)) != len(q.relevant_fact_ids)
                    or (q.relevant_fact_ids and q.split == "development"
                        and tuple(q.relevant_fact_ids) != self.relevant_fact_ids.get(q.query_id))):
                raise ValueError("问题的事实引用超出范围或与开发任务不一致")
            if q.intent in ("discovery", "selection") and (
                target_mention(q.text, catalog, self.entity_id) is not False
                or any(target_mention(q.text, catalog, key) is not False for key in owners | brands)
                or (host and host in q.text.casefold())
            ):
                raise ValueError("自然发现题和选型题不能点名目标产品或官网")
        measurement = self.task.measurement_plan
        if measurement.query_version != plan.queries.version:
            raise ValueError("问题集版本不一致")
        if measurement.channel_refs != (plan.channel.channel_id,) or not plan.channel.model_id:
            raise ValueError("每轮须绑定一个已知模型的测量渠道")
        actual = {
            (q.query_id, q.text, c.intent.value, c.cluster_id)
            for c in self.task.intent_clusters for q in c.queries
        }
        expected = {
            (q.query_id, q.text, q.intent.value, q.cluster_id)
            for q in plan.queries.development_queries()
        }
        if expected != actual:
            raise ValueError("实体优化上下文只能包含全部冻结开发题，题文、意图与语义簇须一致")
        primary = plan.metrics.primary_metric
        if self.measurement_mode == "natural" and self.judge_version != NATURAL_JUDGE_VERSION:
            raise ValueError("自然观测的冻结判分版本不匹配")
        for metric in (plan.metrics.primary_metric, *plan.metrics.protection_metrics):
            if not is_entity_metric(metric.metric_id):
                raise ValueError("主指标及保护指标必须是已注册的实体指标，引用和采集质量仅供诊断")
            if self.measurement_mode == "natural" and metric.metric_id not in NATURAL_METRICS:
                raise ValueError(f"自然测量暂不支持 {metric.metric_id} 作为主指标或保护指标")
            definition = METRICS[metric.metric_id]
            if metric.higher_is_better != definition.higher_is_better:
                raise ValueError(f"{metric.metric_id} 的改善方向与注册定义不一致")
            if metric is primary and not set(metric.intent_scope) <= set(definition.primary_intents):
                raise ValueError("实体主指标与任务意图不匹配")
            if (self.measurement_mode == "natural"
                    and not set(metric.intent_scope) <= {q.intent for q in plan.queries.development_queries()}):
                raise ValueError("自然测量指标缺少相应意图的开发题")
            if not set(metric.intent_scope) <= {q.intent for q in plan.queries.hidden_validation_queries()}:
                raise ValueError("冻结验收指标缺少对应的留出题")
            # 只读观察可以登记历史小样本，但不能由此生成干预效果结论。
            if self.task.allowed_actions != {EntityAction.OBSERVE}:
                applicable = [q for q in plan.queries.hidden_validation_queries() if q.intent in metric.intent_scope]
                if len({q.cluster_id for q in applicable}) < 2:
                    raise ValueError(f"{metric.metric_id} 至少需要两个独立留出语义簇")
                if metric is primary and len(applicable) * measurement.repeats < self.thresholds.min_pairs:
                    raise ValueError("主指标留出题不能满足冻结的最小配对数")
        if self.sampling and not self.sampling.extractor_model and (
            self.task.allowed_actions != {EntityAction.OBSERVE}
            or any(m.metric_id == "fact_error_rate" for m in (primary, *plan.metrics.protection_metrics))
        ):
            raise ValueError("事实错误率与干预任务须在采样前冻结断言抽取模型")
        self.evaluation_task(plan)

    def evaluation_task(self, plan: TaskPlan) -> EntityOptimizationTask:
        groups = defaultdict(list)
        for q in plan.queries.hidden_validation_queries():
            groups[(q.cluster_id, q.intent.value)].append(QueryItem(query_id=q.query_id, text=q.text))
        clusters = tuple(
            IntentCluster(cluster_id=key, intent=intent, queries=queries)
            for (key, intent), queries in groups.items()
        )
        return EntityOptimizationTask.model_validate({
            **self.task.model_dump(), "intent_clusters": clusters,
        })

    def retest_config(self, plan: TaskPlan) -> RetestConfig:
        metrics = dict(RetestConfig().intent_metrics)
        metrics[IntentType.COMPARISON] = RetestMetricSpec(name="comparison_accuracy", higher_is_better=True)
        for spec in (*plan.metrics.protection_metrics, plan.metrics.primary_metric):
            for intent in spec.intent_scope:
                metrics[IntentType(intent.value)] = RetestMetricSpec(
                    name=spec.metric_id, higher_is_better=spec.higher_is_better,
                )
        return RetestConfig(
            intent_metrics=metrics, target_entity_id=self.entity_id,
            expected_model_version=plan.channel.model_id, expected_judge_version=self.judge_version,
            min_pair_coverage=1,
            max_attempts_per_slot=1 + min(2, plan.budget.max_retries),
        )

    def _metrics(self) -> NaturalMetrics:
        return NaturalMetrics(
            task=self.task, entity_id=self.entity_id, measurement_mode=self.measurement_mode,
            sampling=self.sampling, min_valid_rate=self.min_valid_rate,
            min_decidable_rate=self.min_decidable_rate, min_valid_per_query=self.min_valid_per_query,
        )

    def baseline(self, answers: tuple[ObservedAnswer, ...]) -> dict:
        return self._metrics().baseline(answers)

    def quality(self, answers: tuple[ObservedAnswer, ...], metrics: MetricPlan | None = None) -> dict:
        return self._metrics().quality(answers, metrics)

    @classmethod
    def load(cls, document: TaskDocument) -> Self:
        raw = document.artifacts.get("scope", "")
        if not raw or sha256_text(raw) != document.task.plan.plan.entity_scope_sha256:
            raise TaskTransitionError("任务没有匹配的已冻结实体范围")
        scope = cls.model_validate_json(raw)
        if scope.task.task_id != document.task.task_id:
            raise TaskTransitionError("实体任务 ID 不一致")
        return scope
