"""产品档案、竞品、来源及格式校验。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator

from agentgeo.core import ContractModel


def _require_http_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("必须是 http(s) URL")
    return value


class SourceRef(ContractModel):
    source_id: str = Field(min_length=1)
    title: str = ""
    url: str = Field(min_length=1)
    retrieved_at: date | None = None

    @field_validator("url")
    @classmethod
    def _url_must_be_http(cls, value: str) -> str:
        return _require_http_url(value)


class ProfileFact(ContractModel):
    fact_id: str = Field(min_length=1)
    attribute: str = Field(min_length=1)
    value: str = Field(min_length=1)
    source_ids: tuple[str, ...] = Field(min_length=1)
    review_status: str = "pending_user_confirmation"
    visibility: Literal["internal", "public"] = "public"
    confidence: str = "official"
    notes: str = ""

    @field_validator("source_ids")
    @classmethod
    def _unique_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("source_ids 不能重复")
        if any(not item.strip() for item in value):
            raise ValueError("source_ids 不能含空字符串")
        return value


class Competitor(ContractModel):
    name: str = Field(min_length=1)
    kind: str = "competitor"
    aliases: tuple[str, ...] = ()
    website: str | None = None

    @field_validator("website")
    @classmethod
    def _website_is_url(cls, value: str | None) -> str | None:
        if value is not None:
            return _require_http_url(value)
        return value


class EntityProfile(ContractModel):
    """可复用的规范实体档案。

    ``facts`` 每条都必须带 source_ids；``entity_name / company /
    facts / competitors / sources`` 为必填。
    """

    profile_version: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    entity_name: str = Field(min_length=1)
    company: str = Field(min_length=1)
    website: str | None = None
    aliases: tuple[str, ...] = ()
    facts: tuple[ProfileFact, ...] = Field(min_length=1)
    competitors: tuple[Competitor, ...] = Field(min_length=1)
    sources: tuple[SourceRef, ...] = Field(min_length=1)
    review_status: str = "draft"
    industry: str = ""
    as_of: date | None = None

    @field_validator("website")
    @classmethod
    def _website_is_url(cls, value: str | None) -> str | None:
        return _require_http_url(value) if value is not None else None

    @field_validator("aliases")
    @classmethod
    def _aliases_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("aliases 不能重复")
        if any(not alias.strip() for alias in value):
            raise ValueError("aliases 不能含空字符串")
        return value

    @model_validator(mode="after")
    def _validate_cross_refs(self) -> Self:
        source_ids = [item.source_id for item in self.sources]
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("sources.source_id 不能重复")
        known_sources = set(source_ids)
        for fact in self.facts:
            unknown = set(fact.source_ids) - known_sources
            if unknown:
                raise ValueError(
                    f"事实 {fact.fact_id} 引用了不存在的来源：" + ", ".join(sorted(unknown))
                )
        fact_ids = [item.fact_id for item in self.facts]
        if len(set(fact_ids)) != len(fact_ids):
            raise ValueError("facts.fact_id 不能重复")
        comp_names = [item.name for item in self.competitors]
        if len(set(comp_names)) != len(comp_names):
            raise ValueError("competitors.name 不能重复")
        return self

    @property
    def approved_facts(self) -> tuple[ProfileFact, ...]:
        facts = tuple(f for f in self.facts if f.review_status == "approved" and f.visibility == "public")
        if not facts:
            raise ValueError("没有可用于出题的已批准事实")
        return facts

    def fact(self, fact_id: str) -> ProfileFact:
        for item in self.facts:
            if item.fact_id == fact_id:
                return item
        raise KeyError(fact_id)


@dataclass(frozen=True)
class WebsiteCheck:
    url: str
    reachable: bool
    status_code: int | None = None
    error: str = ""


def validate_entity_profile_document(document: dict[str, Any]) -> EntityProfile:
    """按规范 schema（Pydantic 生成的 JSON Schema）校验一个档案对象。"""
    return EntityProfile.model_validate(document)


def check_website_accessible(
    url: str, *, timeout: float = 8.0, opener=None
) -> WebsiteCheck:
    """轻量网站可达性检查；opener 可在测试中注入（模拟 HTTP）。"""
    try:
        request = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": "Mozilla/5.0 (AgentGEO entity-factory check)"},
        )
        if opener is None:
            response = urllib.request.urlopen(request, timeout=timeout)
        else:
            response = opener(request, timeout)
        code = getattr(response, "status", None) or response.getcode()
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
        return WebsiteCheck(url=url, reachable=200 <= int(code) < 400, status_code=int(code))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return WebsiteCheck(url=url, reachable=False, error=f"{type(exc).__name__}: {exc}")


def export_entity_profile_schema(path: str | Path) -> Path:
    """写出规范 EntityProfile 的 JSON Schema（draft 2020-12）。"""
    schema = EntityProfile.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    out = Path(path)
    out.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out
