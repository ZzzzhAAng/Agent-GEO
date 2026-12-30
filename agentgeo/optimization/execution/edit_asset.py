"""规则编辑、受限模型输入和编辑版本衔接。"""
from __future__ import annotations

import html
from datetime import datetime
from typing import Sequence

from agentgeo.core import Fact, sha256_text
from agentgeo.core.html_visibility import VisibleHTMLParser
from agentgeo.core.protocols import EVIDENCE_LINK_VERSION, EXTRACTIVE_BLUF_VERSION, FACT_TABLE_VERSION
from agentgeo.knowledge import (
    AssetModificationDenied,
    AssetVersion,
    InformationAsset,
    model_task_view,
    require_editable_asset,
)
from agentgeo.measurement import render_asset_text
from agentgeo.measurement.evidence.excerpts import approved_excerpt
from agentgeo.measurement.evidence.fact_binding import bind_fact
from agentgeo.measurement.evidence.public_links import has_bound_link, public_source
from agentgeo.optimization.planning.contracts import PlanAction

from .contracts import PatchGenerationError, PatchGenerator, PatchProposal


class _EditPositions(VisibleHTMLParser):
    """只记录可见段落与正文结束位置，其他区域的源代码逐字保留。"""

    def __init__(self, source: str):
        self.paragraphs: list[int] = []
        self.article_end: int | None = None
        super().__init__(source)

    def on_start(self, tag):
        if tag == "p":
            self.paragraphs.append(self.source_offset())

    def on_end(self, tag):
        if tag == "article":
            self.article_end = self.source_offset()


class ApprovedFactInsertionGenerator:
    """按批准事实补充说明。仅对独立成段、主体和原值完全匹配的否定句作纠正。"""

    generator_version = "approved-fact-append-v1"

    async def generate(
        self,
        *,
        task,
        action: PlanAction,
        asset: InformationAsset,
        facts: Sequence[Fact],
    ) -> PatchProposal:
        if not facts:
            raise PatchGenerationError("没有可写入的批准事实")
        raw = asset.active_version.content
        positions = _EditPositions(raw)
        if len(facts) == 1:
            fact = facts[0]
            if asset.subject_entity_ids == (fact.entity_id,) and fact.display_value.startswith("支持"):
                subject = task.snapshot.entity(fact.entity_id).canonical_name
                # 仅原句完整保留全部限定时才可原位纠正，其他句型交由独立核验。
                scope = (fact.applies_to_version or "") + "".join(fact.conditions)
                name = html.escape(subject + scope, quote=False)
                value = html.escape(fact.display_value, quote=False)
                incorrect = f"<p>{name}不{value}。</p>"
                targets = [i for i in positions.paragraphs if raw.startswith(incorrect, i)]
                if len(targets) == 1:
                    start, = targets
                    return PatchProposal(
                        content=raw[:start] + f"<p>{name}{value}。</p>" + raw[start + len(incorrect):],
                        summary="依据已批准事实纠正目标主体的否定句",
                        fact_ids=(fact.fact_id,), generator_version="approved-fact-correction-v1",
                    )
        current = render_asset_text(raw)
        missing = []
        for fact in facts:
            matches = bind_fact(current, fact, task.snapshot.catalog, asset.subject_entity_ids)
            if (not any(m.status == "support" for m in matches)
                    or any(m.negated and m.status in {"conflict", "uncertain"} for m in matches)):
                missing.append(fact)
        if not missing:
            return PatchProposal(
                content=asset.active_version.content, summary="当前版本已经包含全部批准事实",
                fact_ids=tuple(fact.fact_id for fact in facts), generator_version=self.generator_version,
            )
        items = "\n".join(
            f"<li>{html.escape(fact.statement(), quote=False)}</li>"
            for fact in missing
        )
        fragment = (
            "<section>\n<h2>已核实信息</h2>\n"
            f"<ul>\n{items}\n</ul>\n</section>"
        )
        end = positions.article_end
        updated = (raw[:end] + "\n" + fragment + "\n" + raw[end:] if end is not None
                   else raw.rstrip() + "\n" + fragment + "\n")
        return PatchProposal(
            content=updated,
            summary=f"追加已批准事实说明：{action.title}",
            fact_ids=tuple(fact.fact_id for fact in facts),
            generator_version=self.generator_version,
        )


class FactCorrectionGenerator:
    """仅允许单主体、单事实的精确原位纠正。"""

    generator_version = "fact-correction-v1"

    async def generate(self, *, task, action, asset, facts):
        from agentgeo.tools.facts.correction import locate_correction

        if len(facts) != 1 or asset.subject_entity_ids != (facts[0].entity_id,):
            raise PatchGenerationError("纠错需要唯一主体和一条批准事实")
        fact, = facts
        version = asset.active_version
        correction = locate_correction(
            asset_id=asset.asset_id, base_version_id=version.version_id,
            expected_content_sha256=version.content_sha256, content=version.content,
            subject=task.snapshot.entity(fact.entity_id).canonical_name, fact=fact,
        )
        content = correction.apply(version.content, asset_id=action.target_asset_id, version_id=version.version_id)
        return PatchProposal(
            content=content, fact_ids=(fact.fact_id,), generator_version=self.generator_version,
            summary=f"依据 {fact.fact_id} 纠正{fact.attribute}，原文区间 "
                    f"[{correction.start}, {correction.start + len(correction.original_text)})",
        )


class FactTableGenerator:
    """按行动批准的事实逐行生成表格。"""

    generator_version = FACT_TABLE_VERSION

    async def generate(self, *, task, action, asset, facts):
        from agentgeo.tools.facts.table import update_fact_table

        rows = [(task.snapshot.entity(f.entity_id).canonical_name, f) for f in facts]
        return PatchProposal(
            content=update_fact_table(asset.active_version.content, rows),
            summary=f"按批准依据更新 {len(facts)} 条产品参数及适用条件",
            fact_ids=tuple(f.fact_id for f in facts), generator_version=self.generator_version,
        )


class EvidenceLinkGenerator:
    generator_version = EVIDENCE_LINK_VERSION

    async def generate(self, *, task, action, asset, facts):
        from agentgeo.tools.facts.linking import append_links

        rows = []
        versions = []
        for fact in facts:
            source = public_source(task, fact, asset.asset_id)
            if not source:
                raise PatchGenerationError("没有可核实的公开证据页及当前版本，须补证")
            if has_bound_link(task, asset, fact):
                continue
            subject = task.snapshot.entity(fact.entity_id).canonical_name
            rows.append((subject + fact.statement() + "。", source.source_url))
            versions.append(source.active_version_id)
        return PatchProposal(
            content=append_links(asset.active_version.content, rows),
            fact_ids=tuple(f.fact_id for f in facts), generator_version=self.generator_version,
            summary="添加已核实的公开依据，来源版本 " + "、".join(versions),
        )


class ExcerptGenerator:
    """只把已核实的原文前置，不能从摘要提示或模型返回值重建原文。"""

    generator_version = EXTRACTIVE_BLUF_VERSION
    edit_tool = "bluf_optimization"

    async def generate(self, *, task, action, asset, facts):
        from agentgeo.tools.html.summary import update_summary

        by_id = {f.fact_id: f for f in facts}
        sentences = [approved_excerpt(task, asset.asset_id, by_id[span.fact_id], span) for span in action.excerpts]
        if not sentences:
            raise PatchGenerationError("前置缺少截断原句")
        fragment = "".join(f"<p>{html.escape(s, quote=False)}。</p>" for s in sentences)
        return PatchProposal(
            content=update_summary(asset.active_version.content, fragment),
            fact_ids=action.fact_ids, generator_version=self.generator_version,
            summary="按沙箱实际截断区间前置获准原句",
        )


_LOCAL_GENERATORS = {
    "evidence_linking": EvidenceLinkGenerator,
    "approved_fact_insertion": ApprovedFactInsertionGenerator,
    "fact_correction": FactCorrectionGenerator,
    "fact_table": FactTableGenerator,
}


def local_generator(tool: str):
    return _LOCAL_GENERATORS[tool]()


def is_local_generator(generator: PatchGenerator) -> bool:
    # 不能用 isinstance，外部子类也必须经过模型输入授权。
    return type(generator) is ExcerptGenerator or type(generator) in _LOCAL_GENERATORS.values()


def generator_tool(generator):
    # 子类可以实现同一种编辑操作，但仍须经 is_local_generator 单独判定数据可见范围。
    for name, implementation in _LOCAL_GENERATORS.items():
        if isinstance(generator, implementation):
            return name
    return getattr(generator, "edit_tool", None)


def model_edit_inputs(task, action, asset, facts, model_id):
    original = require_editable_asset(task, asset.asset_id)
    if action.target_asset_id != asset.asset_id or original != asset or not asset.allows_public_model(model_id):
        raise AssetModificationDenied(asset.asset_id, "目标资产未授权该模型处理")
    view = model_task_view(task, model_id=model_id, asset_ids={asset.asset_id}, fact_ids=set(action.fact_ids))
    allowed = {f.fact_id: f for f in view.facts_for_generation()}
    if (not view.snapshot.assets or not set(action.fact_ids) <= allowed.keys()
            or any(allowed.get(f.fact_id) != f for f in facts)):
        raise AssetModificationDenied(asset.asset_id, "资产或依据未授权该模型处理")
    return view, view.snapshot.asset(asset.asset_id)


async def generate_edit(generator: PatchGenerator, task, action, asset, facts, assets):
    """仅内置规则可以读取本地完整任务。其他处理器只能收到授权后的工作版本。"""
    if not is_local_generator(generator):
        task = task.model_copy(update={
            "snapshot": task.snapshot.model_copy(update={"assets": tuple(assets)}),
        })
        task, asset = model_edit_inputs(task, action, asset, facts, getattr(generator, "model_id", None))
    return await generator.generate(task=task, action=action, asset=asset, facts=facts)


def apply_edit(asset: InformationAsset, proposal: PatchProposal, timestamp: datetime) -> InformationAsset:
    """在当前版本上追加一个不可变版本，调用方负责登记补丁。"""
    base_version = asset.active_version
    version_id = f"{base_version.version_id}:edit-{sha256_text(proposal.content)[:10]}"
    if any(item.version_id == version_id for item in asset.versions):
        raise ValueError("生成的新版本 ID 已存在。")
    new_version = AssetVersion.create(
        version_id=version_id,
        content=proposal.content,
        captured_at=timestamp,
        published_at=None,
    )
    new_asset = asset.model_copy(
        update={
            "versions": (*asset.versions, new_version),
            "active_version_id": version_id,
        }
    )
    return new_asset
