"""M0.2 冻结的协议、工具白名单与基础指标定义。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping, get_args


PROTOCOL_VERSION = "m0.2-v2"
LEGACY_PAGE_PROTOCOL = "m0.2-v1"
BASELINE_DATASET_VERSION = "chinese-smoke-frozen-v1"
# 企业任务可固定编辑器或由规则在许可范围内逐项选择。单页模型协议仍使用下方的 ALLOWED_TOOLS。
LocalEditTool = Literal["approved_fact_insertion", "fact_correction", "fact_table", "evidence_linking"]
FactModelTool = Literal["entity_injection", "bluf_optimization"]
EntityEditTool = Literal[LocalEditTool, FactModelTool]
PageEditTool = Literal[FactModelTool, "structure_optimization"]
RetiredPageTool = Literal["data_serialization", "intent_realignment"]
EditPolicy = Literal[EntityEditTool, "auto"]
LOCAL_EDIT_TOOLS = frozenset(get_args(LocalEditTool))
ENTITY_EDIT_TOOLS = frozenset(get_args(EntityEditTool))
FAQ_VERSION = "approved-fact-faq-v2"
EXTRACTIVE_BLUF_VERSION = "bluf-excerpt-v1"
EVIDENCE_LINK_VERSION = "evidence-link-v1"
FACT_TABLE_VERSION = "fact-table-v1"
FACT_TABLE_HEADERS = ("产品", "适用版本", "属性", "批准值", "条件")
# 数值与单位合写时可识别的单位。单独声明的 Fact.unit 也可使用其他单位。
FACT_UNITS = ("万元", "元", "小时", "个月", "分钟", "工作日", "天", "日", "周", "月", "年",
              "秒", "%", "倍", "家", "个", "名", "人", "台", "次", "GB", "TB", "MB")

FACT_MODEL_TOOLS = frozenset(get_args(FactModelTool))
ALLOWED_TOOLS = frozenset(get_args(PageEditTool))
LEGACY_PAGE_TOOLS = ALLOWED_TOOLS.union(get_args(RetiredPageTool))


def active_page_tools(granted: frozenset[str]) -> frozenset[str]:
    """旧记录可读。执行只取原授权交集，不推断替代工具。"""
    if not granted <= LEGACY_PAGE_TOOLS:
        raise PermissionError("包含单页协议之外的工具")
    active = ALLOWED_TOOLS.intersection(granted)
    if granted and not active:
        raise PermissionError("旧任务仅授权已退役工具，需重新规划并明确授权")
    return active


@dataclass(frozen=True)
class MetricDefinition:
    metric_id: str
    numerator: str
    denominator: str
    missing_policy: str


BASELINE_METRICS: Mapping[str, MetricDefinition] = MappingProxyType(
    {
        "citation_rate": MetricDefinition(
            metric_id="citation_rate",
            numerator="target_cited_samples",
            denominator="valid_samples",
            missing_policy="有效样本数为 0 时返回空值，不记为 0",
        ),
        "target_mentioned_rate": MetricDefinition(
            metric_id="target_mentioned_rate",
            numerator="target_mentioned_samples",
            denominator="valid_samples",
            missing_policy="有效样本数为 0 时返回空值，不记为 0",
        ),
        "valid_sample_rate": MetricDefinition(
            metric_id="valid_sample_rate",
            numerator="valid_samples",
            denominator="planned_samples",
            missing_policy="计划样本数为 0 时返回空值",
        ),
    }
)
