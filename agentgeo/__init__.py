"""AgentGEO 企业级 GEO 核心业务模块。

本包不依赖 experiments 目录中的实验代码和数据。
"""

from importlib import import_module


def _compat_exports(exports: dict[str, str]):
    """只在调用方访问导出名时加载目标，避免包初始化反向装载上层。"""
    def resolve(name: str):
        if name not in exports:
            raise AttributeError(name)
        module, _, attr = exports[name].rpartition(".")
        return getattr(import_module(module), attr)

    return resolve


def _package_exports(
    namespace: dict, modules: dict[str, tuple[str, ...]], aliases: dict[str, str] | None = None,
):
    """包的公开名称、按需导入和 dir() 共用一份声明，首次访问后缓存对象。"""
    exports = dict(aliases or {})
    for module, names in modules.items():
        for name in names:
            if name in exports:
                raise ValueError(f"重复的包导出 {name}")
            exports[name] = f"{module}.{name}"
    resolve = _compat_exports(exports)

    def load(name: str):
        value = resolve(name)
        namespace[name] = value
        return value

    def members():
        return sorted(namespace.keys() | exports.keys())

    return list(exports), load, members
