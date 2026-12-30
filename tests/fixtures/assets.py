"""内容版本、补丁与受限资料。"""
from __future__ import annotations

from agentgeo import knowledge, projects
from agentgeo.core import CompetitorSnapshot, ContentVersion

from tests.fixtures.entities import NOW, PAGE_TIME, change


def make_version(**overrides) -> ContentVersion:
    values = {
        "version_id": "v0",
        "entity_id": "yunheng",
        "version_number": 0,
        "html": "<article><h1>云衡ERP</h1></article>",
        "created_at": PAGE_TIME,
    }
    values.update(overrides)
    return ContentVersion.create(**values)


def make_snapshot(**overrides) -> CompetitorSnapshot:
    values = {
        "document_id": "zhizao",
        "title": "智造ERP",
        "html": "<article>智造ERP支持私有化部署。</article>",
        "captured_at": PAGE_TIME,
    }
    values.update(overrides)
    return CompetitorSnapshot.create(**values)


def replace_text(asset, text, *, same_version=False):
    version = knowledge.AssetVersion.create(
        version_id=asset.active_version_id if same_version else asset.asset_id + "-fixture",
        content=text, captured_at=NOW, published_at=NOW.date(),
    )
    return change(asset, active_version_id=version.version_id, versions=(version,))


SECRET = "内部测试代号Zebra"


def internal_asset(asset, *, key="internal", permissions=None):
    asset = change(asset, asset_id=key, title=SECRET, visibility="internal",
                   source_url="https://private.invalid/notes", permissions=permissions)
    return replace_text(asset, f"<p>甲产品。{SECRET}。</p>")


def with_assets(task, *assets):
    return change(task, snapshot=change(task.snapshot, assets=assets))


def content_patch(n, fact_ids=()):
    return projects.ContentPatch(
        patch_id=f"change{n}", entity_id="yunheng", asset_id="home",
        from_version_id=f"v{n-1}", to_version_id=f"v{n}",
        from_content=f"内容{n-1}", to_content="支持私有化部署" if fact_ids else f"内容{n}", fact_ids=fact_ids,
    )
