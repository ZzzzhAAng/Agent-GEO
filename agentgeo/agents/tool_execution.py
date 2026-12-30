"""执行内容优化工具的最小端口。

调用方可注入 ``tool_executor``，未提供时由模型编辑适配器按需加载正式工具。
"""
from __future__ import annotations

from typing import Protocol


class ToolExecutorPort(Protocol):
    """把一句话工具决策转换成修改后 HTML 的执行器。"""

    async def execute_tool_async(
        self,
        *,
        tool_name: str,
        tool_arguments: dict[str, str],
        target_content: str,
        context_before: str = "",
        context_after: str = "",
        core_idea: str = "",
        previous_modifications: str = "",
    ) -> tuple[str, list[str]]: ...
