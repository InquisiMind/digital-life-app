"""执行进程每一拍唤醒前，把启动时装进内存的登记表和磁盘对齐。

引擎是「主进程 + 每个实例一个执行进程」。装模块、管理面保存配置都发生在主进程：它自己的
注册表当场改了，执行进程的注册表是启动时按文件装的，不自己跟一遍就得等到重启——装完
模块，实例看不见新工具、不认识新的事件类型；改了全局唤醒模板，实例还在用旧的。

对账很便宜：文件没变就是读两份小文件加一份 local.yaml；变了才重连 MCP server 枚举工具。
主进程不需要这个：改登记的请求它自己处理，当场就改了自己的注册表。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _sync_mcp() -> bool:
    import interfaces.tools as tools

    if not tools._loaded:
        return False  # 工具还没装载：装载时自然按现在的文件装
    from interfaces.tools import mcp_tools

    return mcp_tools.sync_mcp_tools()


def _sync_events() -> bool:
    from domain.lifecycle.event_registry import sync_event_types

    return sync_event_types()


def sync_registries() -> dict[str, bool]:
    """对齐工具表和事件类型表，返回各自动没动：{"mcp": bool, "events": bool}。一张失败不拦另一张。"""
    done: dict[str, bool] = {}
    for name, sync in (("mcp", _sync_mcp), ("events", _sync_events)):
        try:
            done[name] = bool(sync())
        except Exception:  # noqa: BLE001 — 对账出错不拖垮这一拍，下一拍再看
            logger.warning("registry sync failed: %s", name, exc_info=True)
            done[name] = False
    return done
