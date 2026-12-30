"""按用途显式选择工具集，加载其他组不会扩大已有注册表。"""
from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from inspect import signature
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool
    from pydantic import BaseModel


def _standard():
    from .BlufOptimization import BlufOptimizationInput, optimize_bluf
    from .EntityInjection import EntityInjectionInput, inject_entities
    from .StructureOptimization import StructureOptimizationInput, optimize_structure

    return (
        ("entity_injection", inject_entities, EntityInjectionInput),
        ("bluf_optimization", optimize_bluf, BlufOptimizationInput),
        ("structure_optimization", optimize_structure, StructureOptimizationInput),
    )


def _preprocessing():
    from .NoiseIsolator import NoiseIsolationInput, isolate_noise

    return (("noise_isolation", isolate_noise, NoiseIsolationInput),)


def _build(func, schema, name, description=None):
    from langchain_core.tools import StructuredTool

    if schema is not None:
        # 在模型调用前发现声明与函数签名不一致，包括缺少的注入参数。
        signature(func).bind(**dict.fromkeys(schema.model_fields))
    return StructuredTool.from_function(func=func, args_schema=schema, name=name, description=description)


class ToolRegistry:
    def __init__(self, builtins: Callable | None = None):
        self._builtins = builtins

    @cached_property
    def _entries(self) -> dict[str, BaseTool]:
        tools = {}
        if self._builtins:
            for name, func, schema in self._builtins():
                if name in tools:
                    raise ValueError(f"工具名重复 {name}")
                tools[name] = _build(func, schema, name)
        return tools

    @property
    def tools(self):
        return MappingProxyType(self._entries)

    def register(
        self, func: Callable, args_schema: type[BaseModel] | None = None,
        name: str | None = None, description: str | None = None,
    ) -> BaseTool:
        """自定义工具使用独立的 ToolRegistry()。内置集合只读。"""
        if self._builtins:
            raise ValueError("不能修改内置工具集")
        tool = _build(func, args_schema, name, description)
        if tool.name in self._entries:
            raise ValueError(f"工具名重复 {tool.name}")
        self._entries[tool.name] = tool
        return tool

    def get_tool(self, name: str) -> BaseTool | None:
        return self._entries.get(name)

    def get_all_tools(self) -> list[BaseTool]:
        return list(self._entries.values())


registry = ToolRegistry(_standard)
preprocessing_registry = ToolRegistry(_preprocessing)
