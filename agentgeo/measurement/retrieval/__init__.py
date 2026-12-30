"""固定语料检索。保留原模块的公开名称。"""
from agentgeo import _package_exports


__all__, __getattr__, __dir__ = _package_exports(globals(), {
    "agentgeo.measurement.retrieval.corpus": (
        "RetrievalConfig", "CorpusChunk", "CorpusDocument", "FrozenCorpus", "build_frozen_corpus",
    ),
    "agentgeo.measurement.retrieval.search": (
        "RetrievalHit", "RetrievalResult", "retrieve", "SupportOccurrence",
        "find_value_occurrences", "find_fact_occurrences", "value_has_negated_occurrence",
        "value_has_positive_occurrence",
    ),
    "agentgeo.measurement.evidence.text": ("render_asset_text",),
})
