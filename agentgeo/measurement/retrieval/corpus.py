"""选择获准的公开生效版本，分块并冻结语料及指纹。"""
from __future__ import annotations

import json
from datetime import date
from typing import Self

from pydantic import ConfigDict, Field, model_validator

from agentgeo.core import ContentVersion, ContractModel, sha256_text
from agentgeo.knowledge import KnowledgeSnapshot

from ..evidence.text import render_asset_text


class RetrievalConfig(ContractModel):
    version: str = Field(default="char-bm25-v2", min_length=1)
    chunk_chars: int = Field(default=280, ge=40, le=4000)
    chunk_overlap: int = Field(default=40, ge=0, le=1000)
    top_k: int = Field(default=4, ge=1, le=50)
    max_context_chars: int = Field(default=900, ge=1, le=100_000)

    @model_validator(mode="after")
    def _validate_overlap(self) -> Self:
        if self.chunk_overlap >= self.chunk_chars:
            raise ValueError("chunk_overlap 必须小于 chunk_chars")
        return self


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


def _document(asset_id: str, title: str, version_id: str, html: str, config: RetrievalConfig) -> CorpusDocument | None:
    text = render_asset_text(html)
    if not text:
        return None
    chunks = _chunk_text(asset_id, version_id, text, config)
    if not chunks:
        return None
    return CorpusDocument(
        asset_id=asset_id,
        asset_version_id=version_id,
        title=title,
        content_sha256=sha256_text(html),
        text=text,
        text_sha256=sha256_text(text),
        chunks=chunks,
    )


def build_page_corpus(page: ContentVersion, config: RetrievalConfig) -> FrozenCorpus:
    """单页离线实验沿用同一可见正文和分块规则，不读取企业快照。"""
    document = _document(page.entity_id, page.entity_id, page.version_id, page.html, config)
    if document is None:
        raise ValueError("单页实验缺少可检索的正文")
    return _freeze(page.version_id, page.content_sha256, config, [document])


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
        if not asset.public_readable:
            continue
        published_at = asset.active_version.published_at
        if published_at is not None and published_at > as_of:
            continue
        version = asset.active_version
        document = _document(asset.asset_id, asset.title, version.version_id, version.content, resolved)
        if document is not None:
            documents.append(document)
    return _freeze(snapshot.snapshot_id, sha256_text(snapshot.model_dump_json()), resolved, documents)


def _freeze(snapshot_id: str, snapshot_sha: str, resolved: RetrievalConfig,
            documents: list[CorpusDocument]) -> FrozenCorpus:
    payload = {
        "source_snapshot_id": snapshot_id,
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
        source_snapshot_id=snapshot_id,
        source_snapshot_sha256=snapshot_sha,
        config=resolved,
        documents=tuple(documents),
    )
