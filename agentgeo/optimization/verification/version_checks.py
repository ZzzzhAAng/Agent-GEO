"""核对行动和补丁的一一对应关系、历史版本、正文指纹与链接。"""
from __future__ import annotations

from bs4 import BeautifulSoup

from agentgeo.core import FactVisibility, sha256_text
from agentgeo.core.protocols import EVIDENCE_LINK_VERSION, EXTRACTIVE_BLUF_VERSION, FACT_TABLE_VERSION
from agentgeo.measurement.evidence.public_links import public_source
from agentgeo.knowledge import AssetControl, AssetKind, EntityOptimizationTask, KnowledgeSnapshot
from agentgeo.optimization.execution.contracts import ActionExecutionStatus, EntityExecutionResult
from agentgeo.optimization.planning.contracts import PlanActionType

from .contracts import GroupVerificationFinding, finding


def _hrefs(html: str) -> set[str]:
    return {
        anchor["href"]
        for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True)
    }


def check_links(asset_id, accepted_html, candidate_html, facts, task=None):
    findings = []
    accepted_hrefs = _hrefs(accepted_html)
    candidate_hrefs = _hrefs(candidate_html)
    missing_links = sorted(accepted_hrefs - candidate_hrefs)
    if missing_links:
        findings.append(
            finding(
                "deleted_link",
                "候选稿删除了原始链接：" + ", ".join(missing_links),
                asset_id=asset_id,
            )
        )
    added = candidate_hrefs - accepted_hrefs
    if not added:
        return findings
    allowed = {f.source_ref for f in facts if task and accepted_html and public_source(task, f, asset_id)}
    for href in sorted(added - allowed):
        findings.append(finding("unapproved_link", "候选链接没有对应的当前公开证据版本。", asset_id=asset_id))
    return findings


def _check_patch_actions(candidate_actions, patches_by_action):
    findings = []
    for action in candidate_actions:
        patch = patches_by_action.get(action.action_id)
        if patch is None:
            continue
        if patch.action_id != action.action_id:
            findings.append(
                finding(
                    "patch_action_mismatch",
                    "补丁行动 ID 不一致。",
                    asset_id=patch.asset_id,
                )
            )
        if action.action_type == PlanActionType.EDIT_EXISTING_ASSET:
            if (
                patch.change_kind != "edited"
                or patch.asset_id != action.target_asset_id
                or patch.asset_id != action.output_asset_id
            ):
                findings.append(
                    finding(
                        "patch_action_mismatch",
                        "编辑行动与补丁资产/类型不一致。",
                        asset_id=patch.asset_id,
                    )
                )
        elif action.action_type == PlanActionType.CREATE_ASSET:
            if (
                patch.change_kind != "created"
                or patch.asset_id != action.output_asset_id
                or action.target_asset_id is not None
            ):
                findings.append(
                    finding(
                        "patch_action_mismatch",
                        "新建行动与补丁资产/类型不一致。",
                        asset_id=patch.asset_id,
                    )
                )
        else:
            findings.append(
                finding(
                    "patch_action_mismatch",
                    "非编辑/新建行动不能产生候选补丁。",
                    asset_id=patch.asset_id,
                )
            )
        versions = {"evidence_linking": EVIDENCE_LINK_VERSION, "fact_table": FACT_TABLE_VERSION}
        if action.excerpts:
            versions["bluf_optimization"] = EXTRACTIVE_BLUF_VERSION
        if action.edit_tool in versions and versions[action.edit_tool] != patch.generator_version:
            findings.append(finding("editor_version_mismatch", "补丁生成器版本与冻结编辑器不一致。",
                                    asset_id=patch.asset_id))
        if patch.generator_version != action.generator_version:
            findings.append(finding(
                "patch_generator_mismatch", "补丁与行动登记的生成器版本不同。", asset_id=patch.asset_id,
            ))
        if patch.new_version_id != action.new_version_id:
            findings.append(
                finding(
                    "patch_version_mismatch",
                    "行动新版本与补丁新版本不一致。",
                    asset_id=patch.asset_id,
                )
            )
        if action.base_version_id != patch.base_version_id:
            findings.append(
                finding(
                    "patch_version_mismatch",
                    "行动基础版本与补丁基础版本不一致。",
                    asset_id=patch.asset_id,
                )
            )
        if not patch.fact_ids or not set(patch.fact_ids) <= set(action.fact_ids):
            findings.append(
                finding(
                    "patch_fact_scope_mismatch",
                    "补丁事实不在行动授权事实范围内。",
                    asset_id=patch.asset_id,
                )
            )
    return findings


def _check_history(accepted_assets, candidate_assets, patches_by_asset):
    findings = []
    for asset_id, accepted_asset in accepted_assets.items():
        candidate_asset = candidate_assets.get(asset_id)
        if candidate_asset is None:
            continue
        patches = patches_by_asset.get(asset_id, [])
        if not patches:
            if candidate_asset != accepted_asset:
                findings.append(
                    finding(
                        "unexpected_asset_change",
                        "没有对应补丁但资产发生改变。",
                        asset_id=asset_id,
                    )
                )
            continue
        metadata_changed = accepted_asset.model_dump(
            exclude={"versions", "active_version_id"}
        ) != candidate_asset.model_dump(
            exclude={"versions", "active_version_id"}
        )
        if metadata_changed:
            findings.append(
                finding(
                    "metadata_changed",
                    "已有资产的标题、主体、权限或公开元数据被改变。",
                    asset_id=asset_id,
                )
            )
        old_versions = accepted_asset.versions
        new_versions = candidate_asset.versions
        if (
            len(new_versions) < len(old_versions)
            or new_versions[: len(old_versions)] != old_versions
        ):
            findings.append(
                finding(
                    "version_history_changed",
                    "已有版本历史被删除或改写。",
                    asset_id=asset_id,
                )
            )
        appended = new_versions[len(old_versions) :]
        if len(appended) != len(patches):
            findings.append(
                finding(
                    "version_count_mismatch",
                    "追加版本数量与补丁数量不一致。",
                    asset_id=asset_id,
                )
            )
        base_version = accepted_asset.active_version_id
        for patch, version in zip(patches, appended):
            if patch.change_kind != "edited":
                findings.append(
                    finding(
                        "patch_kind_mismatch",
                        "已有资产出现非编辑补丁。",
                        asset_id=asset_id,
                    )
                )
            if patch.base_version_id != base_version:
                findings.append(
                    finding(
                        "version_chain_mismatch",
                        "补丁基础版本与上一版本不衔接。",
                        asset_id=asset_id,
                        version_id=patch.new_version_id,
                    )
                )
            if patch.new_version_id != version.version_id:
                findings.append(
                    finding(
                        "version_chain_mismatch",
                        "补丁新版本未按顺序进入资产版本链。",
                        asset_id=asset_id,
                        version_id=patch.new_version_id,
                    )
                )
            if (patch.new_content_sha256 != version.content_sha256
                    or version.content_sha256 != sha256_text(version.content)):
                findings.append(
                    finding(
                        "content_hash_mismatch",
                        "补丁内容哈希与资产版本不一致。",
                        asset_id=asset_id,
                        version_id=version.version_id,
                    )
                )
            if version.published_at is not None:
                findings.append(
                    finding(
                        "unauthorized_publish",
                        "候选版本尚未获发布授权却标记为已发布。",
                        asset_id=asset_id,
                        version_id=version.version_id,
                    )
                )
            base_version = patch.new_version_id
        if candidate_asset.active_version_id != base_version:
            findings.append(
                finding(
                    "version_chain_mismatch",
                    "候选资产当前版本不是最新补丁版本。",
                    asset_id=asset_id,
                )
            )
    return findings


def _check_new_assets(new_asset_ids, candidate_assets, patches_by_asset):
    findings = []
    for asset_id in new_asset_ids:
        asset = candidate_assets[asset_id]
        patches = patches_by_asset.get(asset_id, [])
        if len(patches) != 1 or patches[0].change_kind != "created":
            findings.append(
                finding(
                    "new_asset_patch_mismatch",
                    "新资产必须来自唯一的新建补丁。",
                    asset_id=asset_id,
                )
            )
            continue
        patch = patches[0]
        if (
            asset.kind != AssetKind.FAQ
            or asset.control != AssetControl.OWNED_EDITABLE
            or asset.visibility != FactVisibility.PUBLIC
        ):
            findings.append(
                finding(
                    "new_asset_metadata_invalid",
                    "新资产必须是可编辑且进入隔离候选的 FAQ。",
                    asset_id=asset_id,
                )
            )
        if len(asset.versions) != 1:
            findings.append(
                finding(
                    "new_asset_version_count_invalid",
                    "新资产在本次行动中必须只有一个初始版本。",
                    asset_id=asset_id,
                )
            )
        if patch.base_version_id is not None:
            findings.append(
                finding(
                    "new_asset_base_version_invalid",
                    "新建补丁不能声明基础版本。",
                    asset_id=asset_id,
                )
            )
        if asset.active_version_id != patch.new_version_id:
            findings.append(
                finding(
                    "new_asset_version_mismatch",
                    "新资产当前版本不是新建补丁版本。",
                    asset_id=asset_id,
                )
            )
        version = asset.active_version
        if (
            version.version_id != patch.new_version_id
            or version.content_sha256 != patch.new_content_sha256
            or version.content_sha256 != sha256_text(version.content)
        ):
            findings.append(
                finding(
                    "content_hash_mismatch",
                    "新资产版本内容哈希与补丁不一致。",
                    asset_id=asset_id,
                )
            )
        if version.published_at is not None:
            findings.append(
                finding(
                    "unauthorized_publish",
                    "新建候选资产尚未获发布授权却标记为已发布。",
                    asset_id=asset_id,
                    version_id=version.version_id,
                )
            )
        if asset.fact_ids != patch.fact_ids:
            findings.append(
                finding(
                    "new_asset_fact_mismatch",
                    "新资产关联事实与补丁事实不一致。",
                    asset_id=asset_id,
                )
            )
    return findings


def check_versions(
    task: EntityOptimizationTask, execution: EntityExecutionResult, candidate: KnowledgeSnapshot,
) -> tuple[list[GroupVerificationFinding], tuple[str, ...]]:
    """按行动、补丁、版本和实际正文核对变更范围。"""
    accepted = task.snapshot
    findings = []
    accepted_assets = {item.asset_id: item for item in accepted.assets}
    candidate_assets = {item.asset_id: item for item in candidate.assets}
    eligible = {item.fact_id: item for item in task.facts_for_generation()}
    candidate_actions = [
        item
        for item in execution.actions
        if item.status == ActionExecutionStatus.CANDIDATE_CREATED
    ]
    patches_by_action = {
        item.action_id: item for item in execution.patch_records
    }
    candidate_action_ids = {item.action_id for item in candidate_actions}
    if (not candidate_actions or len(patches_by_action) != len(execution.patch_records)
            or candidate_action_ids != set(patches_by_action)):
        findings.append(
            finding(
                "patch_action_mismatch",
                "候选行动与补丁记录不能一一对应。",
            )
        )
    expected_new = {
        action.output_asset_id
        for action in candidate_actions
        if action.target_asset_id is None and action.output_asset_id is not None
    }
    new_asset_ids = set(candidate_assets) - set(accepted_assets)
    if new_asset_ids != expected_new:
        findings.append(
            finding(
                "undeclared_new_asset",
                "候选快照新增资产与计划中的新建行动不一致。",
            )
        )
    deleted = set(accepted_assets) - set(candidate_assets)
    if deleted:
        findings.append(
            finding(
                "asset_deleted",
                "候选快照删除了已接受资产：" + ", ".join(sorted(deleted)),
            )
        )
    patches_by_asset: dict[str, list] = {}
    for patch in execution.patch_records:
        patches_by_asset.setdefault(patch.asset_id, []).append(patch)
    changed_ids = set(patches_by_asset) | new_asset_ids
    findings.extend(_check_patch_actions(candidate_actions, patches_by_action))
    findings.extend(_check_history(accepted_assets, candidate_assets, patches_by_asset))
    findings.extend(_check_new_assets(new_asset_ids, candidate_assets, patches_by_asset))
    for asset_id in sorted(changed_ids):
        asset = candidate_assets.get(asset_id)
        if asset is None:
            continue
        original = accepted_assets.get(asset_id)
        before = original.active_version.content if original else ""
        ids = {key for patch in patches_by_asset.get(asset_id, ()) for key in patch.fact_ids}
        facts = [eligible[key] for key in sorted(ids) if key in eligible]
        findings.extend(check_links(asset_id, before, asset.active_version.content, facts, task))
    return findings, tuple(sorted(changed_ids))
