"""从同一份冻结实体目录解析正文名称，保留未消歧的主体集合。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .relations import EntityCatalog


@dataclass(frozen=True)
class EntityNameMatch:
    start: int
    end: int
    entity_ids: frozenset[str]


_ALIAS_LINK = re.compile(r"\s*[（(]\s*(?:又名|别名|简称|亦称)?\s*[:：]?\s*")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>，。；！？”）)]+", re.I)
_GENERIC_VERSION = re.compile(
    r"(?:(?:企业|标准|专业|个人|基础|社区|免费|旗舰|试用|高级|团队|商业|教育|国际|最新)版"
    r"|(?:enterprise|standard|professional|pro|premium|community)(?:\s+edition)?"
    r"|(?:版本\s*)?v?\d+(?:\.\d+)*(?:版)?)", re.I,
)


def version_owners(catalog: EntityCatalog, version_id: str) -> frozenset[str]:
    return frozenset(r.source_id for r in catalog.relations
                     if r.relation_type == "has_version" and r.target_id == version_id)


def _subject_ids(text: str, ids: frozenset[str], catalog: EntityCatalog) -> frozenset[str]:
    """仅把能独立指向产品的版本名折算为产品主体。通用版名仍需上下文。"""
    if len(ids) == 1 and not _GENERIC_VERSION.fullmatch(text.strip()):
        owners = version_owners(catalog, next(iter(ids)))
        if len(owners) == 1:
            return owners
    return ids


def resolve_subject(text: str, catalog: EntityCatalog) -> frozenset[str]:
    return _subject_ids(text, frozenset(e.entity_id for e in catalog.resolve_alias(text)), catalog)


def product_versions(text: str, catalog: EntityCatalog, product: str) -> frozenset[str]:
    """返回在原文中实际出现的版本，保持产品归属和适用版本两个维度。"""
    return frozenset(key for match in entity_names(_URL.sub(" ", text), catalog)
                     for key in match.entity_ids if product in version_owners(catalog, key))


def entity_names(text: str, catalog: EntityCatalog) -> tuple[EntityNameMatch, ...]:
    """优先匹配完整名称，避免短型号命中长型号。只根据明确的同位关系消歧。"""
    names: dict[str, set[str]] = {}
    for entity in catalog.entities:
        for name in (entity.canonical_name, *(alias.text for alias in entity.aliases)):
            names.setdefault(" ".join(name.casefold().split()), set()).add(entity.entity_id)
    if not names:
        return ()

    def pattern(name: str) -> str:
        value = r"\s+".join(re.escape(part) for part in name.split())
        if name[0].isascii() and name[0].isalnum():
            value = r"(?<![a-z0-9_])" + value
        if name[-1].isascii() and name[-1].isalnum():
            value += r"(?![a-z0-9_])"
        return value

    expression = "|".join(pattern(name) for name in sorted(names, key=len, reverse=True))
    result: list[EntityNameMatch] = []
    for match in re.finditer(expression, text, flags=re.IGNORECASE):
        ids = frozenset(names.get(" ".join(match.group().casefold().split()), ()))
        if not ids:
            continue
        if (result and text[match.end():].lstrip().startswith(("）", ")"))
                and _ALIAS_LINK.fullmatch(text[result[-1].end:match.start()])):
            previous = result[-1]
            common = ids & previous.entity_ids
            if len(common) == 1:
                result[-1] = EntityNameMatch(previous.start, previous.end, common)
                ids = common
        result.append(EntityNameMatch(match.start(), match.end(), ids))
    return tuple(result)


def assertion_subjects(quote: str, catalog: EntityCatalog) -> frozenset[str]:
    """只在明确归属结构中排除提供方。并列主体、无主语和代词不推断。"""
    text = _URL.sub(" ", quote)
    names = [EntityNameMatch(m.start, m.end, _subject_ids(text[m.start:m.end], m.entity_ids, catalog))
             for m in entity_names(text, catalog)]
    ids = {key for m in names for key in m.entity_ids}
    for left, right in zip(names, names[1:]):
        if len(left.entity_ids) != 1 or len(right.entity_ids) != 1:
            continue
        if not re.fullmatch(r"\s*(?:旗下的?|的|推出的|提供的)\s*", text[left.end:right.start]):
            continue
        if any(r.source_id in left.entity_ids and r.target_id in right.entity_ids
               and r.relation_type in {"owns_brand", "offers_product"} for r in catalog.relations):
            ids.difference_update(left.entity_ids)
    # 产品名与其明确关联的版本可出现在同一句。
    for relation in catalog.relations:
        if relation.relation_type == "has_version" and relation.source_id in ids:
            ids.discard(relation.target_id)
    return frozenset(ids)


def target_mention(text: str, catalog: EntityCatalog, entity_id: str) -> bool | None:
    """明确提到（含负面提及）为真。只有歧义别名时不计入可判定分母。"""
    # 来源地址中的品牌串不能单独算作回答正文提及，保留可见的链接文字。
    text = _URL.sub(" ", text)
    matches = entity_names(text, catalog)
    if any(m.entity_ids == {entity_id} or
           _subject_ids(text[m.start:m.end], m.entity_ids, catalog) == {entity_id} for m in matches):
        return True
    if any(entity_id in m.entity_ids for m in matches):
        return None
    # 若只有通用版名或跨产品重名版本，不能以目录里暂时只有一个产品为由确定归属。
    for m in matches:
        if not any(entity_id in version_owners(catalog, key) for key in m.entity_ids):
            continue
        if _GENERIC_VERSION.fullmatch(text[m.start:m.end]) and any(
            other.end <= m.start and not text[other.end:m.start].strip(" 的（(")
            and len(other.entity_ids) == 1 and catalog.entity(next(iter(other.entity_ids))).kind == "product"
            for other in matches
        ):
            continue
        return None
    return False
