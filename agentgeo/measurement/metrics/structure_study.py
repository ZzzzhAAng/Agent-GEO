"""单页配对评分。先抽取原句，再检查是否完整保留预先标注的限定条件。"""
from collections import defaultdict
from statistics import mean

from pydantic import Field

from agentgeo.core import QueryItem

from ..retrieval import retrieve
from ..retrieval.corpus import build_page_corpus
from .tool_study import extract_answer


class StudyQuery(QueryItem):
    cluster_id: str = Field(min_length=1)


class StructureProbe(StudyQuery):
    expected_excerpt: str = Field(min_length=1)


def score_structure(page, config, holdout: tuple[StructureProbe, ...]) -> dict:
    corpus = build_page_corpus(page, config)
    groups = defaultdict(list)
    hits, retrieved, split = [], [], []
    for probe in holdout:
        result = retrieve(corpus, probe.text)
        answer = extract_answer(result)
        excerpt = probe.expected_excerpt
        extracted = bool(answer and excerpt in answer[1])
        retained = excerpt in corpus.documents[0].text
        visible = any(h.included and excerpt in h.offered_text for h in result.hits)
        if not retained:
            split.append(probe.query_id)
        if visible:
            retrieved.append(probe.query_id)
        if extracted:
            hits.append(probe.query_id)
        groups[probe.cluster_id].append((retained, visible, extracted))
    clusters = {}
    for name, rows in sorted(groups.items()):
        retained, visible, extracted = map(sum, zip(*rows))
        clusters[name] = {
            "questions": len(rows), "retained": retained, "retrieved": visible,
            "extracted": extracted, "extraction_rate": extracted / len(rows),
        }
    return {
        "content_sha256": page.content_sha256, "corpus_id": corpus.corpus_id,
        "split_excerpt_query_ids": sorted(split), "retrieved_query_ids": sorted(retrieved),
        "clusters": clusters, "extracted_query_ids": sorted(hits),
        "macro_extraction_rate": mean(row["extraction_rate"] for row in clusters.values()),
    }
