"""复测用的两份冻结语料及按处理器授权的判分视图。"""
from __future__ import annotations

from dataclasses import dataclass

from agentgeo.knowledge import EntityOptimizationTask, KnowledgeSnapshot, model_task_view
from agentgeo.measurement.retrieval import FrozenCorpus, RetrievalConfig, build_frozen_corpus

from .contracts import RetestAdmissionError, RetestIndexSummary
from .judge import RetestAnswerProvider, RetestJudge, RuleBasedRetestJudge


def index_summary(corpus: FrozenCorpus) -> RetestIndexSummary:
    return RetestIndexSummary(
        corpus_id=corpus.corpus_id, snapshot_id=corpus.source_snapshot_id,
        source_snapshot_sha256=corpus.source_snapshot_sha256, config_version=corpus.config.version,
        document_count=len(corpus.documents), chunk_count=sum(len(d.chunks) for d in corpus.documents),
    )


@dataclass(frozen=True)
class PreparedCorpora:
    baseline: FrozenCorpus
    candidate: FrozenCorpus
    judge_task: EntityOptimizationTask
    judge_candidate: KnowledgeSnapshot

    @property
    def unchanged(self) -> bool:
        # 快照 ID 改变不代表可检索的内容改变。
        def visible(corpus):
            return [(doc.asset_id, doc.title, doc.text) for doc in corpus.documents]

        return visible(self.baseline) == visible(self.candidate)


def prepare_corpora(
    *, task: EntityOptimizationTask, candidate_snapshot: KnowledgeSnapshot, config: RetrievalConfig,
    changed_fact_ids: frozenset[str], answerer: RetestAnswerProvider, judge: RetestJudge,
) -> PreparedCorpora:
    baseline = build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of, config=config)
    candidate = build_frozen_corpus(snapshot=candidate_snapshot, as_of=task.as_of, config=config)

    def views_for(model_id: str | None):
        # 任一文档缺权均停止整组，避免筛掉部分语料改变实验。
        def view(snapshot, corpus):
            required = {doc.asset_id for doc in corpus.documents}
            scoped = model_task_view(task, model_id=model_id, snapshot=snapshot, asset_ids=required)
            if not required <= {a.asset_id for a in scoped.snapshot.assets}:
                raise RetestAdmissionError("复测语料未授权该处理器使用")
            return scoped

        before = view(task.snapshot, baseline)
        after = view(candidate_snapshot, candidate)
        if not changed_fact_ids <= {f.fact_id for f in before.facts_for_generation()}:
            raise RetestAdmissionError("复测变更的事实来源未授权该处理器使用")
        return before, after.snapshot

    model = getattr(answerer, "model_version", getattr(answerer, "model", None))
    judge_task, judge_candidate = views_for(model)
    # 内置规则可复用回答器的授权，外部判分器及派生类必须单独取得授权。
    if type(judge) is not RuleBasedRetestJudge:
        judge_task, judge_candidate = views_for(getattr(judge, "model_id", None))
    return PreparedCorpora(baseline, candidate, judge_task, judge_candidate)
