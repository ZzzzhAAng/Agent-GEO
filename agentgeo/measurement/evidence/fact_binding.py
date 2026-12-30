"""把批准值和限定范围绑定到同一断言。无法确认的主体和范围不作肯定证据。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from agentgeo.core import Fact
from agentgeo.core.protocols import FACT_UNITS
from agentgeo.knowledge import EntityCatalog, KnowledgeSnapshot
from agentgeo.knowledge.quantities import DECIMAL_PATTERN, normalize_attribute, numeric_value
from agentgeo.knowledge.resolution import assertion_subjects, product_versions, version_owners

from .text import render_asset_text


@dataclass(frozen=True)
class FactMatch:
    start: int
    end: int
    clause: str
    status: Literal["support", "conflict", "other_subject", "other_scope", "uncertain"]
    negated: bool
    incomplete_context: bool = False


_NEGATION = re.compile(r"(?:不|未|没有|没|无|并非|不是|不能|无法|不再|并不|尚未)\s*$")
_UNCERTAIN = re.compile(r"是否|未确认|无法确认|可能|据说|不一定|不保证|不能保证|尚不确定|预计|拟于")
_EDITION = re.compile(r"(?:企业版|标准版|专业版|个人版|基础版|社区版|免费版|旗舰版|试用版)")
_VERSION = re.compile(r"(?<![a-z0-9])v?\d+(?:\.\d+)*(?![a-z0-9.])", re.I)
# Fact.statement() 使用括号内的分号分隔多个限定。段落、句号不能跨越。
_CLAUSE = re.compile(r"(?:[（(][^（）()。！？\n]*[）)]|[^。！？!?；;，,\n（）()])+")
_LIMIT = re.compile(r"仅限于?|限于|限指定|仅面向|只面向|[仅只](?:在|对|适用于?|开放给|提供给)|限(?=\w+版)")
_EXCLUSION = re.compile(r"除外|不包括|不适用于|不含|排除在外")
_RETRACTION = re.compile(
    r"^[」”’\"'（(]?\s*(?:的|这一?|这种|此|该|上述|以上)?(?:说法|表述|描述|消息|结论|声明)?"
    r"(?:是|为|并|系)?(?:不(?:正确|准确|属实|成立|真实|符合事实)|错误|有误|不实|并非(?:事实|如此)|已被否认|尚未证实)"
)
_CONTINUATION = re.compile(r"[,，;；。][ \t]*(?:但(?:是)?|不过|然而|且|其中)?[ \t]*([^，,；;。！？!?\n]+)")


def _dependent_limit(phrase: str) -> bool:
    return bool(_LIMIT.match(phrase) or _EXCLUSION.match(phrase) or phrase.endswith("除外")
                or (phrase.startswith("除") and phrase.endswith("外")))


def _has_objection(text: str, offset: int) -> bool:
    following = _CONTINUATION.match(text, offset)
    if not following:
        return False
    phrase = following[1].strip()
    return _dependent_limit(phrase) or bool(_RETRACTION.match(phrase))


def _incomplete_context(text: str, part: re.Match, match: re.Match, fact: Fact) -> bool:
    """限定和否认可以跨分句否决断言，但不能用相邻分句补足批准条件。"""
    clause = part.group()
    if _RETRACTION.match(clause[match.end():].strip()) or text[part.end():part.end() + 1] in ("？", "?"):
        return True
    qualifiers = tuple(filter(None, (*fact.conditions, fact.applies_to_version)))
    for phrase in (clause[:match.start()], clause[match.end():]):
        if _EXCLUSION.search(phrase) and not any(_EXCLUSION.search(q) and q in phrase for q in qualifiers):
            return True
        for limit in _LIMIT.finditer(phrase):
            if not (phrase[limit.end():].lstrip().startswith(qualifiers)
                    or phrase[limit.start():].startswith(qualifiers)):
                return True
    # 只检查依附于本断言的短语，避免把其他产品或属性的独立说明当作限定。
    if _has_objection(text, part.end()):
        return True
    if part.start() and text[part.start() - 1] in "，,；;":
        end = part.start() - 1
        start = max(text.rfind(mark, 0, end) for mark in "，,；;。！？!?\n") + 1
        return _dependent_limit(text[start:end].strip())
    return False


def contains_term(text: str, value: str) -> bool:
    token = re.escape(value.strip())
    if value[0].isascii() and value[0].isalnum():
        token = r"(?<![a-z0-9])" + token
    if value[-1].isascii() and value[-1].isalnum():
        token += r"(?![a-z0-9]|\.\d)"
    return bool(re.search(token, text, flags=re.I))


def missing_qualifiers(text: str, fact: Fact, catalog: EntityCatalog) -> list[str]:
    missing = [key for key in fact.conditions if not contains_term(text, key)]
    if fact.applies_to_version:
        registered = product_versions(text, catalog, fact.entity_id)
        if registered:
            if len(registered) != 1 or not catalog.entity(next(iter(registered))).matches(fact.applies_to_version):
                missing.append(fact.applies_to_version)
        elif not contains_term(text, fact.applies_to_version):
            missing.append(fact.applies_to_version)
    return missing


def _different_scope(text: str, qualifier: str) -> bool:
    """仅对可辨认的不同版本放行。没有限定的否定句仍需复核。"""
    if _EDITION.fullmatch(qualifier):
        return bool(_EDITION.search(text))
    if _VERSION.fullmatch(qualifier):
        return any(m.group().casefold().startswith("v") or "版本" in text[:m.start()]
                   for m in _VERSION.finditer(text))
    return False


def _quantity_pattern(unit: str) -> str:
    units = sorted(set(FACT_UNITS) | {unit}, key=lambda item: (-len(item), item))
    suffix = "|".join(map(re.escape, filter(None, units)))
    return rf"(?P<value>{DECIMAL_PATTERN})(?:\s*(?P<unit>{suffix}))?(?![\da-zA-Z]|\.\d)"


def _quantity(match: re.Match) -> tuple[Decimal, str]:
    return Decimal(match["value"]), match["unit"] or ""


def _number_token(unit: str) -> str:
    return r"(?<![\da-zA-Z.+-])" + _quantity_pattern(unit)


def contains_fact_value(text: str, fact: Fact) -> bool:
    """抽取的断言和引文都必须包含完整原值，数值按同一单位作精确比较。"""
    expected = numeric_value(fact.value, fact.unit)
    if expected:
        return any(_quantity(m) == expected for m in re.finditer(_number_token(expected[1]), text))
    value = fact.display_value
    return contains_term(text, value[1:] if value.startswith("不支持") else value)


def numeric_disagreements(
    text: str, fact: Fact, catalog: EntityCatalog, subjects: tuple[str, ...],
) -> tuple[FactMatch, ...]:
    """另找同一属性的旧数值。只匹配清晰的属性和值对，避免误用版本号、竞品或相邻字段。"""
    expected = numeric_value(fact.value, fact.unit)
    if not expected or fact.attribute not in text:
        return ()
    pattern = re.compile(
        re.escape(fact.attribute) + r"\s*(?:为期|为|是|[:：|=])?\s*"
        + _quantity_pattern(expected[1])
    )
    results = []
    for part in _CLAUSE.finditer(text):
        clause = part.group()
        for match in pattern.finditer(clause):
            if _quantity(match) == expected:
                continue
            ids = assertion_subjects(clause, catalog)
            if ids and fact.entity_id not in ids:
                continue
            missing = missing_qualifiers(clause, fact, catalog)
            if any(_different_scope(clause, key) for key in missing):
                continue
            ambiguous = (missing or (ids != {fact.entity_id} if ids else subjects != (fact.entity_id,))
                         or _UNCERTAIN.search(clause) or text[part.end():part.end()+1] in ("?", "？")
                         or (not match["unit"] and expected[1]))
            results.append(FactMatch(
                part.start() + match.start("value"), part.start() + match.end(),
                clause.strip(), "uncertain" if ambiguous else "conflict", False,
            ))
    return tuple(results)


def bind_fact(text: str, fact: Fact, catalog: EntityCatalog,
              subjects: tuple[str, ...]) -> tuple[FactMatch, ...]:
    """返回正文中的局部原值及其归属。资产主体只用于补全明确的单主体省略句。"""
    value = fact.display_value
    # 否定事实也须检测同一主体对该能力的正面陈述。
    negative_fact = value.startswith("不支持")
    needle = value[1:] if negative_fact else value
    expected = numeric_value(fact.value, fact.unit)
    if not expected and needle.casefold() not in text.casefold():
        return ()
    if expected:
        pattern = _number_token(expected[1])
    else:
        pattern = re.escape(needle)
        if needle[0].isdigit():
            pattern = r"(?<![\d.])" + pattern
        if needle[-1].isascii() and needle[-1].isalnum():
            pattern += r"(?![a-z0-9]|\.\d)"
    required = fact.conditions
    if fact.applies_to_version:
        required = (*required, fact.applies_to_version)
    result = []
    for part in _CLAUSE.finditer(text):
        clause = part.group()
        for match in re.finditer(pattern, clause, flags=0 if expected else re.I):
            if expected and _quantity(match) != expected:
                continue
            prefix = clause[:match.start()]
            opposite = bool(_NEGATION.search(prefix)) != negative_fact
            ids = assertion_subjects(clause, catalog)
            missing = missing_qualifiers(clause, fact, catalog)
            incomplete = _incomplete_context(text, part, match, fact)
            # 结构化属性行可沿用资产主体。多主体、断言归属不明时交人工。
            if ids and fact.entity_id not in ids:
                status = "other_subject"
            elif (ids and ids != {fact.entity_id}) or (not ids and subjects != (fact.entity_id,)):
                status = "uncertain"
            elif missing:
                status = "other_scope" if any(_different_scope(clause, q) for q in missing) else "uncertain"
            elif any(_EDITION.fullmatch(q) and set(_EDITION.findall(clause)) - {q} for q in required):
                # 同句把该能力扩展至多个版本，单个版本的事实不足以证明整句。
                status = "uncertain"
            elif incomplete or _UNCERTAIN.search(prefix):
                status = "uncertain"
            elif any(re.search(r"(?:非|不含|除外|不适用)\s*" + re.escape(q), clause) for q in required):
                status = "uncertain"
            elif (expected or fact.unit or needle[0].isdigit() or "：" in prefix or ":" in prefix) and (
                fact.attribute.casefold() not in prefix.casefold()
            ):
                status = "uncertain"
            elif not ids and not opposite and not re.fullmatch(
                r"\s*(?:[-*]|\d+\.)?\s*" + re.escape(fact.attribute) + r"\s*[:：]\s*(?:不)?",
                prefix, flags=re.I,
            ):
                status = "uncertain"
            else:
                status = "conflict" if opposite else "support"
            result.append(FactMatch(part.start() + match.start(), part.start() + match.end(),
                                    clause.strip(), status, opposite, incomplete))
    return tuple(result)


def _supports_evidence(text: str, fact: Fact, catalog: EntityCatalog, subjects: tuple[str, ...]) -> bool:
    """对照原句核对，允许审核人提供单主体的独立字段值，禁止截掉否定词。"""
    value = text.strip(" 。")
    expected = numeric_value(fact.value, fact.unit)
    if subjects == (fact.entity_id,) and (
        value == fact.display_value or (expected is not None and numeric_value(value) == expected)
    ):
        return not fact.conditions and not fact.applies_to_version and not assertion_subjects(text, catalog)
    matches = bind_fact(text, fact, catalog, subjects)
    if (not matches or any(m.status != "support" for m in matches)
            or (expected and numeric_disagreements(text, fact, catalog, subjects))):
        return False
    for match in matches:
        if not fact.applies_to_version and (
            product_versions(match.clause, catalog, fact.entity_id)
            or any(edition not in fact.conditions for edition in _EDITION.findall(match.clause))
            or any(v.group().casefold().startswith("v") and v.group() not in fact.conditions
                   for v in _VERSION.finditer(match.clause))
        ):
            return False
    return True


def source_supports_quote(visible: str, quote: str, fact: Fact, catalog: EntityCatalog,
                          subjects: tuple[str, ...]) -> bool:
    """摘录必须能定位到可见原句。每次出现都需保留问号、分号和前后限定。"""
    located = False
    for sentence in re.finditer(r"[^。！？!?\n]+[。！？!?]?", visible):
        if quote not in sentence.group():
            continue
        located = True
        if (_has_objection(visible, sentence.end() - 1)
                or not _supports_evidence(sentence.group(), fact, catalog, subjects)):
            return False
    return located


def validate_product_evidence(snapshot: KnowledgeSnapshot, product: str) -> None:
    """接入时同时验证摘录、所在原句和同一适用范围内的已批准事实。"""
    catalog = snapshot.catalog
    grouped: dict[tuple, list[Fact]] = {}
    rendered = {}
    for record in snapshot.current_fact_records():
        fact, evidence = record.fact, record.evidence
        if fact.entity_id != product or fact.review_status != "approved":
            continue
        if fact.visibility == "public" and any(
            not asset.public_evidence for asset in snapshot.evidence_assets(record)
        ):
            raise ValueError(f"{fact.fact_id} 证据来源未授权作为公开事实依据")
        subjects = (product,)
        quote = " ".join(evidence.quote.split())
        valid_source = True
        if evidence.asset_id:
            asset = snapshot.asset(evidence.asset_id)
            subjects = asset.subject_entity_ids
            if product not in subjects or (asset.source_url and asset.source_url != fact.source_ref):
                raise ValueError(f"{fact.fact_id} 证据资产与产品或已审核来源不一致")
            version = next(v for v in asset.versions if v.version_id == evidence.asset_version_id)
            if version.version_id not in rendered:
                rendered[version.version_id] = render_asset_text(version.content)
            visible = rendered[version.version_id]
            if quote not in visible:
                raise ValueError(f"{fact.fact_id} 证据摘录须来自可见正文")
            valid_source = source_supports_quote(visible, quote, fact, catalog, subjects)
        if not valid_source or not _supports_evidence(quote, fact, catalog, subjects):
            raise ValueError(f"{fact.fact_id} 证据不能确认主体、肯否、数值单位或适用范围，请人工复核完整原句")
        versions = [e.entity_id for e in catalog.entities if e.kind == "version"
                    and fact.applies_to_version and e.matches(fact.applies_to_version)]
        if fact.applies_to_version and (len(versions) != 1 or version_owners(catalog, versions[0]) != {product}):
            raise ValueError(f"{fact.fact_id} 适用版本无法唯一确定")
        key = (normalize_attribute(fact.attribute), tuple(versions), frozenset(fact.conditions))
        peers = grouped.setdefault(key, [])
        number = numeric_value(fact.value, fact.unit)
        for other in peers:
            if (fact.effective_from and other.effective_to and fact.effective_from > other.effective_to
                    or other.effective_from and fact.effective_to and other.effective_from > fact.effective_to):
                continue
            x, y = fact.display_value.casefold(), other.display_value.casefold()
            other_number = numeric_value(other.value, other.unit)
            if (x == "不" + y or y == "不" + x or
                    (number is not None and other_number is not None and number != other_number)):
                raise ValueError(f"事实 {fact.fact_id} 与 {other.fact_id} 的有效口径冲突，须人工复核")
        peers.append(fact)
