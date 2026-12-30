"""离线单工具对照的独立评分。候选不会写回项目或进入正式复测。"""
from __future__ import annotations

from collections import defaultdict
from statistics import mean
import re

from bs4 import BeautifulSoup

from agentgeo.core.protocols import EVIDENCE_LINK_VERSION, FACT_TABLE_VERSION

from ..evidence.fact_binding import bind_fact, numeric_disagreements
from ..retrieval import build_frozen_corpus, retrieve


def _rate(hits, total):
    return {"numerator": hits, "denominator": total, "rate": hits / total if total else None}


def _verdict(text, fact, catalog, subjects):
    args = text, fact, catalog, subjects
    matches = bind_fact(*args)
    scoped = fact.conditions or fact.applies_to_version
    disagreements = numeric_disagreements(*args)
    errors = any(m.status == "conflict" for m in (*matches, *disagreements))
    for match in matches:
        if match.status not in {"other_subject", "other_scope"} and scoped and re.search(
            r"全部版本|所有版本|全版本|全系列|任意版本|所有客户|任何客户|所有企业", match.clause
        ):
            errors = True
    uncertain = any(m.status == "uncertain" for m in disagreements) or any(
        m.status == "uncertain" and (m.incomplete_context or m.negated or scoped) for m in matches
    )
    correct = any(m.status == "support" for m in matches)
    return correct, errors, bool(correct and not errors and not uncertain)


def _facts(snapshot, corpus, facts):
    rows = {}
    for doc in corpus.documents:
        subjects = snapshot.asset(doc.asset_id).subject_entity_ids
        for fact in facts:
            if fact.entity_id in subjects:
                rows[doc.asset_id, fact.fact_id] = _verdict(doc.text, fact, snapshot.catalog, subjects)
    return rows


def _outside(html, regions, tool):
    page = BeautifulSoup(html, "html.parser")
    # 只豁免预先圈定的事实文字，保留标签、链接、顺序及未授权区域。
    for name in regions:
        nodes = page.find_all(id=name)
        if len(nodes) != 1:
            return None
        for node in nodes[0].find_all(string=True):
            if not node.find_parent("a"):
                node.replace_with("…")
    if tool == "bluf_optimization":
        additions = page.select("div.geo-summary-box")
    elif tool in ("fact_table", "evidence_linking"):
        marker = FACT_TABLE_VERSION if tool == "fact_table" else EVIDENCE_LINK_VERSION
        additions = page.find_all(attrs={"data-agentgeo": marker})
    elif tool == "approved_fact_insertion":
        additions = [s for s in page.find_all("section") if s.h2 and s.h2.text == "已核实信息" and s.ul]
    else:
        additions = []
    for node in additions:
        node.decompose()
    return re.sub(r">\s+<", "><", str(page).strip())


def _terms(text):
    return set(re.findall(r"[a-z0-9]+", text.casefold())) | set(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))


def extract_answer(result):
    """固定抽取基线。按问题重叠选可见的一条完整原句，无法匹配时弃答。"""
    query = _terms(result.query)
    best, answer = 0, None
    for hit in result.hits:
        if not hit.included:
            continue
        lines = re.split(r"[。！？\n]", hit.offered_text)
        if hit.truncated:
            lines = lines[:-1]
        for line in lines:
            score = len(query & _terms(line))
            if score > best:
                best, answer = score, (hit.asset_id, line)
    return answer


def _grade(snapshot, corpus, query, facts):
    # 先生成再读目标事实，禁止通过答案键选择句子。
    result = retrieve(corpus, query.text)
    answer = extract_answer(result)
    if not answer:
        return False
    source_id, text = answer
    subjects = snapshot.asset(source_id).subject_entity_ids
    return all(facts[fid].entity_id in subjects and
               _verdict(text, facts[fid], snapshot.catalog, subjects)[2] for fid in query.relevant_fact_ids)


def score_arm(*, task, candidate, config, source_order, asset_id, regions, holdout, tool):
    original = build_frozen_corpus(snapshot=task.snapshot, as_of=task.as_of, config=config)
    edited = build_frozen_corpus(snapshot=candidate, as_of=task.as_of, config=config)
    if tuple(d.asset_id for d in original.documents) != source_order:
        raise ValueError("来源集合或顺序与已冻结对照不一致")
    if tuple(d.asset_id for d in edited.documents) != source_order:
        raise ValueError("候选丢失了冻结语料中的来源，不能纳入配对统计")
    facts = {f.fact_id: f for f in task.facts_for_generation()}
    before = _facts(task.snapshot, original, facts.values())
    after = _facts(candidate, edited, facts.values())
    prior = _outside(task.snapshot.asset(asset_id).active_version.content, regions, tool)
    current = _outside(candidate.asset(asset_id).active_version.content, regions, tool)
    unrelated = prior is None or prior != current or any(
        a != candidate.asset(a.asset_id) for a in task.snapshot.assets if a.asset_id != asset_id
    )
    grouped = defaultdict(list)
    for query in holdout:
        grouped[query.cluster_id].append(query)
    clusters = {}
    for name, queries in sorted(grouped.items()):
        ids = {fid for query in queries for fid in query.relevant_fact_ids}
        kept = [key for key in before if key[1] in ids and before[key][0]]
        wrong = [key for key in before if key[1] in ids and before[key][1]]
        scoped = [fid for fid in ids if facts[fid].conditions or facts[fid].applies_to_version]
        valid = sum(_grade(candidate, edited, q, facts) for q in queries)
        clusters[name] = {
            "fact_retention": _rate(sum(after[key][0] for key in kept), len(kept)),
            "error_elimination": _rate(sum(after[key][2] for key in wrong), len(wrong)),
            "scope_accuracy": _rate(sum(after[asset_id, fid][2] for fid in scoped), len(scoped)),
            "holdout_accuracy": _rate(valid, len(queries)),
        }
    return {"clusters": clusters, "non_target_changed": unrelated,
            "macro_holdout_accuracy": mean(v["holdout_accuracy"]["rate"] for v in clusters.values())}
