"""执行内容优化工具的最小端口。

核心 Agent 只依赖这个协议。具体的工具实现（例如旧研究引擎里的工具注册表）
由调用方通过 ``tool_executor`` 注入，核心包不导入它。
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
