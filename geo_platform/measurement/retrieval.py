"""冻结公开语料、固定分块与只接收问题的确定性检索。

检索器只使用公开资产的当前版本。返回结果保留排名、完整块、实际提供
字符数和截断位置，供诊断区分“未检索”和“检索后被上下文预算截断”。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Self

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from pydantic import ConfigDict, Field, model_validator

from geo_platform.core import (
    ContractModel,
    FactVisibility,
    sha256_text,
)
from geo_platform.knowledge import KnowledgeSnapshot


class RetrievalConfig(ContractModel):
    version: str = Field(default="char-bm25-v1", min_length=1)
    chunk_chars: int = Field(default=280, ge=40, le=4000)
    chunk_overlap: int = Field(default=40, ge=0, le=1000)
    top_k: int = Field(default=4, ge=1, le=50)
    max_context_chars: int = Field(default=900, ge=1, le=100_000)

    @model_validator(mode="after")
    def _validate_overlap(self) -> Self:
        if self.chunk_overlap >= self.chunk_chars:
            raise ValueError("chunk_overlap 必须小于 chunk_chars")
        return self


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _inline_text(node: Tag) -> str:
    return _clean_text(node.get_text(" ", strip=True))


def _render_node(node) -> list[str]:
    if isinstance(node, NavigableString):
        return []
    if not isinstance(node, Tag):
        return []
    name = node.name.lower()
    if name in {"script", "style", "noscript", "template"}:
        return []
    if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        text = _inline_text(node)
        return [f"{'#' * int(name[1])} {text}"] if text else []
    if name in {"ul", "ol"}:
        lines: list[str] = []
        for index, item in enumerate(node.find_all("li", recursive=False), start=1):
            text = _inline_text(item)
            if text:
                prefix = "- " if name == "ul" else f"{index}. "
                lines.append(prefix + text)
        return lines
    if name == "table":
        rows: list[str] = []
        for row_index, row in enumerate(node.find_all("tr")):
            cells = [
                _inline_text(cell)
                for cell in row.find_all(["th", "td"], recursive=False)
            ]
            if not cells:
                continue
            rows.append("| " + " | ".join(cells) + " |")
            if row_index == 0 and row.find("th"):
                rows.append("| " + " | ".join("---" for _ in cells) + " |")
        return rows
    if name in {"p", "blockquote"}:
        text = _inline_text(node)
        return [text] if text else []
    if name in {"br", "hr", "img"}:
        return []
    lines: list[str] = []
    for child in node.children:
        lines.extend(_render_node(child))
    if not lines:
        text = _inline_text(node)
        if text:
            return [text]
    return lines


def render_asset_text(content: str) -> str:
    """保留标题、列表和表格的确定性可见文本，不保留属性或脚本。"""
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    lines: list[str] = []
    for child in soup.children:
        lines.extend(_render_node(child))
    if not lines:
        plain = _clean_text(soup.get_text(" ", strip=True))
        if plain:
            lines.append(plain)
    return "\n".join(line for line in lines if line).strip()


class CorpusChunk(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    chunk_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    asset_version_id: str = Field(min_length=1)
    ordinal: int = Field(ge=0)
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    text: str = Field(min_length=1)
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_chunk(self) -> Self:
        if self.end <= self.start:
            raise ValueError("分块结束位置必须晚于开始位置")
        if self.end - self.start != len(self.text):
            raise ValueError("分块字符区间与文本长度不一致")
        if self.text_sha256 != sha256_text(self.text):
            raise ValueError("分块哈希与文本不一致")
        return self


class CorpusDocument(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    asset_id: str = Field(min_length=1)
    asset_version_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    text: str = Field(min_length=1)
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunks: tuple[CorpusChunk, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_document(self) -> Self:
        if self.text_sha256 != sha256_text(self.text):
            raise ValueError("资产文本哈希不一致")
        if len({item.chunk_id for item in self.chunks}) != len(self.chunks):
            raise ValueError("同一资产的分块 ID 不能重复")
        for chunk in self.chunks:
            if (
                chunk.asset_id != self.asset_id
                or chunk.asset_version_id != self.asset_version_id
            ):
                raise ValueError("分块与资产文档的版本不一致")
            if self.text[chunk.start : chunk.end] != chunk.text:
                raise ValueError("分块文本不在文档字符区间内")
        return self


class FrozenCorpus(ContractModel):
    corpus_id: str = Field(min_length=1)
    source_snapshot_id: str = Field(min_length=1)
    source_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    config: RetrievalConfig
    documents: tuple[CorpusDocument, ...] = ()

    @model_validator(mode="after")
    def _validate_corpus(self) -> Self:
        if len({item.asset_id for item in self.documents}) != len(
            self.documents
        ):
            raise ValueError("语料资产 ID 不能重复")
        chunk_ids = [
            chunk.chunk_id
            for document in self.documents
            for chunk in document.chunks
        ]
        if len(set(chunk_ids)) != len(chunk_ids):
            raise ValueError("语料分块 ID 必须全局唯一")
        return self


def _chunk_text(
    asset_id: str,
    version_id: str,
    text: str,
    config: RetrievalConfig,
) -> tuple[CorpusChunk, ...]:
    chunks: list[CorpusChunk] = []
    start = 0
    ordinal = 0
    length = len(text)
    while start < length:
        end = min(length, start + config.chunk_chars)
        final_chunk = end == length
        if not final_chunk:
            minimum = start + max(int(config.chunk_chars * 0.6), 1)
            boundary = -1
            for marker in ("\n", "。", "；", "！", "？"):
                position = text.rfind(marker, minimum, end)
                if position > boundary:
                    boundary = position
            if boundary >= minimum:
                end = boundary + 1
        piece = text[start:end]
        if piece:
            chunks.append(
                CorpusChunk(
                    chunk_id=f"{asset_id}@{version_id}#{ordinal}",
                    asset_id=asset_id,
                    asset_version_id=version_id,
                    ordinal=ordinal,
                    start=start,
                    end=end,
                    text=piece,
                    text_sha256=sha256_text(piece),
                )
            )
            ordinal += 1
        if final_chunk:
            break
        start = max(start + 1, end - config.chunk_overlap)
    return tuple(chunks)


def _document_from_asset(asset, config: RetrievalConfig) -> CorpusDocument | None:
    version = asset.active_version
    text = render_asset_text(version.content)
    if not text:
        return None
    chunks = _chunk_text(asset.asset_id, version.version_id, text, config)
    if not chunks:
        return None
    return CorpusDocument(
        asset_id=asset.asset_id,
        asset_version_id=version.version_id,
        title=asset.title,
        content_sha256=version.content_sha256,
        text=text,
        text_sha256=sha256_text(text),
        chunks=chunks,
    )


def build_frozen_corpus(
    *,
    snapshot: KnowledgeSnapshot,
    as_of: date,
    config: RetrievalConfig | None = None,
) -> FrozenCorpus:
    """冻结公开、已生效资产的当前版本；内部和未发布资产不进入语料。"""
    resolved = config or RetrievalConfig()
    documents: list[CorpusDocument] = []
    for asset in sorted(snapshot.assets, key=lambda item: item.asset_id):
        if asset.visibility != FactVisibility.PUBLIC:
            continue
        published_at = asset.active_version.published_at
        if published_at is not None and published_at > as_of:
            continue
        document = _document_from_asset(asset, resolved)
        if document is not None:
            documents.append(document)
    snapshot_sha = sha256_text(snapshot.model_dump_json())
    payload = {
        "source_snapshot_id": snapshot.snapshot_id,
        "source_snapshot_sha256": snapshot_sha,
        "config": resolved.model_dump(mode="json"),
        "documents": [item.model_dump(mode="json") for item in documents],
    }
    corpus_id = "corpus-" + sha256_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return FrozenCorpus(
        corpus_id=corpus_id,
        source_snapshot_id=snapshot.snapshot_id,
        source_snapshot_sha256=snapshot_sha,
        config=resolved,
        documents=tuple(documents),
    )


class RetrievalHit(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    rank: int = Field(ge=1)
    chunk_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    asset_version_id: str = Field(min_length=1)
    asset_title: str = Field(min_length=1)
    score: float
    chunk_start: int = Field(ge=0)
    chunk_end: int = Field(ge=1)
    included: bool
    visible_chars: int = Field(ge=0)
    offered_text: str = ""
    truncated: bool

    @model_validator(mode="after")
    def _validate_hit(self) -> Self:
        if self.visible_chars < 0:
            raise ValueError("可见字符数不能为负数")
        if self.included != (self.visible_chars > 0):
            raise ValueError("included 与 visible_chars 不一致")
        if len(self.offered_text) != self.visible_chars:
            raise ValueError("offered_text 长度与 visible_chars 不一致")
        if self.visible_chars > self.chunk_end - self.chunk_start:
            raise ValueError("可见字符数不能超过完整分块")
        return self


class RetrievalResult(ContractModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=False
    )

    retrieval_id: str = Field(min_length=1)
    query: str = Field(min_length=1)
    query_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    corpus_id: str = Field(min_length=1)
    config_version: str = Field(min_length=1)
    hits: tuple[RetrievalHit, ...] = ()
    context_text: str = ""

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if self.query_sha256 != sha256_text(self.query):
            raise ValueError("检索问题哈希不一致")
        ranks = [hit.rank for hit in self.hits]
        if ranks != list(range(1, len(self.hits) + 1)):
            raise ValueError("检索排名必须从 1 连续递增")
        if len({hit.chunk_id for hit in self.hits}) != len(self.hits):
            raise ValueError("检索结果不能重复返回同一分块")
        return self


def _tokenize(text: str) -> list[str]:
    normalized = text.casefold()
    tokens: list[str] = []
    for part in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", normalized):
        if re.fullmatch(r"[a-z0-9]+", part):
            tokens.append(part)
            continue
        if len(part) == 1:
            tokens.append(part)
        else:
            tokens.extend(part[index : index + 2] for index in range(len(part) - 1))
    return tokens


def retrieve(corpus: FrozenCorpus, query: str) -> RetrievalResult:
    """仅按问题和固定语料排名；不插入目标来源，零分块不进入结果。"""
    query = query.strip()
    if not query:
        raise ValueError("检索问题不能为空")
    query_tokens = Counter(_tokenize(query))
    chunks = [chunk for document in corpus.documents for chunk in document.chunks]
    chunk_tokens = [_tokenize(chunk.text) for chunk in chunks]
    if not chunks or not query_tokens:
        ranked: list[tuple[float, int]] = []
    else:
        document_count = len(chunks)
        average_length = (
            sum(len(tokens) for tokens in chunk_tokens) / document_count
        )
        document_frequency = {
            term: sum(term in set(tokens) for tokens in chunk_tokens)
            for term in query_tokens
        }
        scored: list[tuple[float, int]] = []
        for index, tokens in enumerate(chunk_tokens):
            frequencies = Counter(tokens)
            length = len(tokens)
            score = 0.0
            for term, query_frequency in query_tokens.items():
                frequency = frequencies.get(term, 0)
                df = document_frequency.get(term, 0)
                if frequency == 0 or df == 0:
                    continue
                idf = math.log(1 + (document_count - df + 0.5) / (df + 0.5))
                denominator = frequency + 1.2 * (
                    1 - 0.75 + 0.75 * length / average_length
                )
                score += (
                    query_frequency
                    * idf
                    * (frequency * 2.2)
                    / denominator
                )
            if score > 0:
                scored.append((score, index))
        ranked = sorted(
            scored,
            key=lambda item: (
                -item[0],
                chunks[item[1]].asset_id,
                chunks[item[1]].ordinal,
                chunks[item[1]].chunk_id,
            ),
        )[: corpus.config.top_k]
    remaining = corpus.config.max_context_chars
    hits: list[RetrievalHit] = []
    context_blocks: list[str] = []
    for rank, (score, index) in enumerate(ranked, start=1):
        chunk = chunks[index]
        document = next(
            item
            for item in corpus.documents
            if item.asset_id == chunk.asset_id
        )
        visible_chars = min(len(chunk.text), remaining) if remaining > 0 else 0
        if visible_chars > 0:
            remaining -= visible_chars
            offered = chunk.text[:visible_chars]
            context_blocks.append(
                f"[R{rank}] {document.title}\n{offered}"
            )
        else:
            offered = ""
        hits.append(
            RetrievalHit(
                rank=rank,
                chunk_id=chunk.chunk_id,
                asset_id=chunk.asset_id,
                asset_version_id=chunk.asset_version_id,
                asset_title=document.title,
                score=round(float(score), 12),
                chunk_start=chunk.start,
                chunk_end=chunk.end,
                included=visible_chars > 0,
                visible_chars=visible_chars,
                offered_text=offered,
                truncated=visible_chars < len(chunk.text),
            )
        )
    payload = {
        "query": query,
        "corpus_id": corpus.corpus_id,
        "config_version": corpus.config.version,
        "hits": [item.model_dump(mode="json") for item in hits],
    }
    retrieval_id = "retrieval-" + sha256_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return RetrievalResult(
        retrieval_id=retrieval_id,
        query=query,
        query_sha256=sha256_text(query),
        corpus_id=corpus.corpus_id,
        config_version=corpus.config.version,
        hits=tuple(hits),
        context_text="\n\n".join(context_blocks),
    )


@dataclass(frozen=True)
class SupportOccurrence:
    chunk: CorpusChunk
    start: int
    end: int
    negated: bool


_NEGATION_PREFIXES = (
    "不",
    "未",
    "没有",
    "没",
    "无",
    "并非",
    "不是",
    "不能",
    "无法",
)


def _prefix_negated(text: str, start: int) -> bool:
    prefix = text[max(0, start - 6) : start].rstrip()
    return any(prefix.endswith(item) for item in _NEGATION_PREFIXES)


def find_value_occurrences(
    corpus: FrozenCorpus, value: str
) -> tuple[SupportOccurrence, ...]:
    """定位原值并标记紧邻否定词，供证据可见性和来源冲突判断。"""
    needle = value.strip().casefold()
    if not needle:
        return ()
    occurrences: list[SupportOccurrence] = []
    for document in corpus.documents:
        for chunk in document.chunks:
            haystack = chunk.text.casefold()
            start = haystack.find(needle)
            while start >= 0:
                occurrences.append(
                    SupportOccurrence(
                        chunk=chunk,
                        start=start,
                        end=start + len(needle),
                        negated=_prefix_negated(haystack, start),
                    )
                )
                start = haystack.find(needle, start + 1)
    return tuple(occurrences)


def value_has_negated_occurrence(text: str, value: str) -> bool:
    needle = value.strip().casefold()
    if not needle:
        return False
    haystack = text.casefold()
    start = haystack.find(needle)
    while start >= 0:
        if _prefix_negated(haystack, start):
            return True
        start = haystack.find(needle, start + 1)
    return False


def value_has_positive_occurrence(text: str, value: str) -> bool:
    needle = value.strip().casefold()
    if not needle:
        return False
    haystack = text.casefold()
    start = haystack.find(needle)
    while start >= 0:
        if not _prefix_negated(haystack, start):
            return True
        start = haystack.find(needle, start + 1)
    return False
