"""只从冻结的公开资料解析已核对的证据链接，禁止猜测地址或沿用旧版本。"""
from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from agentgeo.core import Fact
from agentgeo.core.html_visibility import is_visible
from agentgeo.knowledge import EntityOptimizationTask

from .fact_binding import bind_fact, source_supports_quote
from .text import render_asset_text


def _public_url(url: str) -> bool:
    if re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if (parts.scheme not in {"https", "http"} or not host or parts.username is not None
                or parts.password is not None or parts.port == 0 or "%" in host):
            return False
    except ValueError:
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        return ("." in host and not host.endswith((".local", ".localhost", ".internal"))
                and not host.split(".")[-1].isdigit()
                and all(re.fullmatch(r"[\w-]+", label) for label in host.split(".")))


def has_bound_link(task, asset, fact):
    page = BeautifulSoup(asset.active_version.content, "html.parser")
    for link in page.find_all("a", href=fact.source_ref):
        block = link.find_parent(["li", "p", "tr"])
        if not block or not is_visible(link):
            continue
        matches = bind_fact(render_asset_text(str(block)), fact, task.snapshot.catalog, asset.subject_entity_ids)
        if matches and all(m.status == "support" for m in matches):
            return True
    return False


def public_source(task: EntityOptimizationTask, fact: Fact, target_id: str):
    """返回原始证据资产。无明确证据定位、未生效、不可公开或摘录失配都交补证。"""
    snapshot = task.snapshot
    record = next((r for r in snapshot.current_fact_records() if r.fact == fact), None)
    if not record or not record.evidence.asset_id or fact not in task.facts_for_generation():
        return None
    proof = record.evidence
    source = snapshot.asset(proof.asset_id)
    target = snapshot.asset(target_id)
    version = source.active_version
    if (source.asset_id == target_id or source.kind not in {"webpage", "help_page", "faq", "third_party"}
            or fact.entity_id not in source.subject_entity_ids or not source.public_evidence
            or not all(a.publishable for a in snapshot.evidence_assets(record))
            or source.source_url != fact.source_ref or not _public_url(fact.source_ref)
            or (target.source_url and target.source_url.split("#")[0] == fact.source_ref.split("#")[0])
            or proof.asset_version_id != version.version_id or not version.published_at
            or version.published_at > task.as_of or version.captured_at > snapshot.captured_at):
        return None
    text = render_asset_text(version.content)
    quote = " ".join(proof.quote.split())
    if not source_supports_quote(text, quote, fact, snapshot.catalog, source.subject_entity_ids):
        return None
    return source
