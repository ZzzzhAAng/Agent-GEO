"""M5.4 实体档案：旧格式适配、schema 校验与官网可达性检查。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .contracts import (
    Competitor,
    EntityProfile,
    ProfileFact,
    SourceRef,
)


@dataclass(frozen=True)
class WebsiteCheck:
    url: str
    reachable: bool
    status_code: int | None = None
    error: str = ""


def load_spatialverse_profile(path: str | Path) -> EntityProfile:
    """把 `entity_profile_v1.json` 的既有结构适配为规范 EntityProfile。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entities = {item["entity_id"]: item for item in raw["entities"]}
    target = raw["target"]
    product = entities[target["primary_entity_id"]]
    company = entities[target["company_entity_id"]]

    sources = tuple(
        SourceRef(
            source_id=item["id"],
            title=item.get("title", ""),
            url=item["url"],
            retrieved_at=(
                date.fromisoformat(item["retrieved_at"])
                if item.get("retrieved_at")
                else None
            ),
        )
        for item in raw.get("sources", [])
    )
    facts = tuple(
        ProfileFact(
            fact_id=item["fact_id"],
            attribute=item["attribute"],
            value=item["value"],
            source_ids=tuple(item.get("source_ids", ())),
            review_status=item.get("review_status", "pending_user_confirmation"),
            confidence=item.get("confidence", "official"),
            notes=item.get("notes", ""),
        )
        for item in raw["facts"]
    )
    competitors = tuple(
        Competitor(
            name=item["name"],
            kind=item.get("type", "competitor"),
            aliases=tuple(item.get("aliases", ())),
        )
        for item in raw.get("confirmed_competitors", [])
    )
    return EntityProfile(
        profile_version=raw.get("profile_version", "spatialverse-entity-profile"),
        entity_id=product["entity_id"],
        entity_name=product["canonical_name"],
        company=company["canonical_name"],
        website=product["website"],
        aliases=tuple(product.get("aliases", ())),
        facts=facts,
        competitors=competitors,
        sources=sources,
        review_status=raw.get("status", "draft"),
        as_of=date.fromisoformat(raw["as_of"]) if raw.get("as_of") else None,
    )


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
    from .contracts import EntityProfile

    schema = EntityProfile.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    out = Path(path)
    out.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out
