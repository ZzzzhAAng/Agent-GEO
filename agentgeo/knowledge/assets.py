"""信息资产及不可变内容版本。"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Self

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel, FactVisibility, sha256_text

from .entities import _require_timezone_aware
from .permissions import AssetAccess, AssetControl, AssetPermissions


class AssetKind(str, Enum):
    WEBPAGE = "webpage"
    FAQ = "faq"
    HELP_PAGE = "help_page"
    PRODUCT_MANUAL = "product_manual"
    THIRD_PARTY = "third_party"
    OTHER = "other"


class AssetVersion(ContractModel):
    version_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime
    published_at: date | None = None

    @field_validator("captured_at")
    @classmethod
    def _captured_at_has_timezone(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def _validate_hash(self) -> Self:
        if self.content_sha256 != sha256_text(self.content):
            raise ValueError("content_sha256 与资产正文不一致")
        return self

    @classmethod
    def create(
        cls,
        *,
        version_id: str,
        content: str,
        captured_at: datetime,
        published_at: date | None = None,
    ) -> Self:
        return cls(
            version_id=version_id,
            content=content,
            content_sha256=sha256_text(content.strip()),
            captured_at=captured_at,
            published_at=published_at,
        )


class InformationAsset(ContractModel, AssetAccess):
    asset_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: AssetKind
    control: AssetControl
    visibility: FactVisibility = FactVisibility.PUBLIC
    # 缺省字段不写入序列化结果，保持已有任务和核验凭据的快照指纹不变。
    permissions: AssetPermissions | None = Field(default=None, exclude_if=lambda v: v is None)
    subject_entity_ids: tuple[str, ...] = Field(min_length=1)
    fact_ids: tuple[str, ...] = ()
    source_url: str | None = None
    versions: tuple[AssetVersion, ...] = Field(min_length=1)
    active_version_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_asset(self) -> Self:
        if self.permissions and self.permissions.publish and self.visibility != FactVisibility.PUBLIC:
            raise ValueError("内部资产不能授权公开发布")
        if len(set(self.subject_entity_ids)) != len(self.subject_entity_ids):
            raise ValueError("资产关联的实体 ID 不能重复")
        if len(set(self.fact_ids)) != len(self.fact_ids):
            raise ValueError("资产关联的事实 ID 不能重复")
        version_ids = [version.version_id for version in self.versions]
        if len(set(version_ids)) != len(version_ids):
            raise ValueError("资产版本 ID 不能重复")
        if self.active_version_id not in version_ids:
            raise ValueError("active_version_id 必须指向本资产的版本")
        return self

    @property
    def active_version(self) -> AssetVersion:
        return next(
            version
            for version in self.versions
            if version.version_id == self.active_version_id
        )
