"""稳定实体标识、类别、名称与别名。"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Self

from pydantic import Field, model_validator

from agentgeo.core import ContractModel


def _require_timezone_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区信息")
    return value


class EntityKind(str, Enum):
    COMPANY = "company"
    BRAND = "brand"
    PRODUCT = "product"
    VERSION = "version"


def _normalized_name(value: str) -> str:
    return " ".join(value.split()).casefold()


class EntityAlias(ContractModel):
    text: str = Field(min_length=1)


class Entity(ContractModel):
    entity_id: str = Field(min_length=1)
    kind: EntityKind
    canonical_name: str = Field(min_length=1)
    aliases: tuple[EntityAlias, ...] = ()

    @model_validator(mode="after")
    def _validate_aliases(self) -> Self:
        names = [_normalized_name(self.canonical_name)]
        for alias in self.aliases:
            normalized = _normalized_name(alias.text)
            if normalized in names:
                raise ValueError("同一实体的规范名和别名不能重复")
            names.append(normalized)
        return self

    def matches(self, text: str) -> bool:
        target = _normalized_name(text)
        return target == _normalized_name(self.canonical_name) or any(
            target == _normalized_name(alias.text) for alias in self.aliases
        )
