"""Per-task model override for the platform content tools.

Tool implementations expect an object with ``invoke`` / ``ainvoke`` (the shape
of ``geo_platform.llm.compat.PlatformChatLLM``).  The caller installs it for the
current asyncio task instead of letting a tool read a global config file.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_llm_override: ContextVar[object | None] = ContextVar(
    "geo_platform_tools_llm_override", default=None
)


@contextmanager
def use_llm_override(llm: Any):
    """Use ``llm`` for tool calls in this task and its child contexts."""
    token = _llm_override.set(llm)
    try:
        yield
    finally:
        _llm_override.reset(token)


def get_llm_from_config(config_path: str = "") -> Any:
    """Return the model installed by :func:`use_llm_override`.

    The parameter is kept for compatibility with the content-tool signatures;
    no configuration file is read by the platform implementation.
    """
    llm = _llm_override.get()
    if llm is None:
        raise RuntimeError(
            "no tool model configured; call use_llm_override(...) first "
            f"(config_path={config_path!r})"
        )
    return llm
