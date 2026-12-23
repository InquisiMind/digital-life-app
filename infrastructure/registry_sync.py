"""执行进程每一拍唤醒前，把启动时装进内存的登记表和磁盘对齐。

引擎是「主进程 + 每个实例一个执行进程」。装模块、管理面保存配置都发生在主进程：它自己的
注册表当场改了，执行进程的注册表是启动时按文件装的，不自己跟一遍就得等到重启——装完
模块，实例看不见新工具、不认识新的事件类型；改了全局唤醒模板，实例还在用旧的。

对账很便宜：文件没变就是读两份小文件加一份 local.yaml；变了才重连 MCP server 枚举工具。
主进程不需要这个：改登记的请求它自己处理，当场就改了自己的注册表。

app 工具（register_tool 注册件）也在这里对账（2026-12-23）：注册面是 dl-cap CLI，
CLI 进程写完 manifest 和源文件就退了，它热载的是自己进程的注册表（即弃）；执行进程
要看见新工具，靠这里按 manifest 指纹对账补载。指纹没变 = stat 几个小文件，零开销。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_app_stamp: str | None = None


def _app_tools_stamp() -> str:
    """app 工具对账指纹：personal + shared + projects 的 manifest mtime/size。"""
    import os
    from pathlib import Path

    from infrastructure.config import get_app_instance_id, get_project_root

    root = Path(get_project_root())
    targets = [
        root / "shared" / "tools" / "tools_manifest.json",
        root / "shared" / "skills" / "skills_manifest.json",
    ]
    try:
        iid = get_app_instance_id()
        if iid:
            targets.append(root / "apps" / iid / "tools" / "tools_manifest.json")
            targets.append(root / "apps" / iid / "skills" / "skills_manifest.json")
    except Exception:  # noqa: BLE001 — 无实例上下文只对 shared
        pass
    try:
        for sub in (root / "projects").glob("*/tools/tools_manifest.json"):
            targets.append(sub)
        for sub in (root / "projects").glob("*/skills/skills_manifest.json"):
            targets.append(sub)
    except Exception:  # noqa: BLE001 — projects 目录不存在按空
        pass
    parts = []
    for p in targets:
        try:
            st = p.stat()
            parts.append(f"{p}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            continue  # manifest 不存在=该 scope 还没注册过东西
    return "|".join(sorted(parts)) or "empty"


def _sync_app_tools() -> bool:
    """manifest 指纹变了就 load_registered_tools 重载 app 工具（幂等热载）。

    返回注册表动没动。指纹没变返回 False（零 IO 之外的开销）。
    """
    global _app_stamp
    import interfaces.tools as tools

    if not tools._loaded:
        return False  # 工具还没装载：装载时自然按现在的文件装
    stamp = _app_tools_stamp()
    if stamp == _app_stamp:
        return False
    _app_stamp = stamp
    from domain.capability.lifecycle import load_registered_tools
    from infrastructure.config import get_app_instance_id

    try:
        iid = get_app_instance_id()
    except Exception:  # noqa: BLE001 — 无上下文也照载 shared/project
        iid = ""
    result = load_registered_tools(iid)
    changed = bool(result.get("loaded") or result.get("failed"))
    if changed:
        logger.info("app tools synced from manifests: %s", result)
    return changed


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
    for name, sync in (("mcp", _sync_mcp), ("app_tools", _sync_app_tools), ("events", _sync_events)):
        try:
            done[name] = bool(sync())
        except Exception:  # noqa: BLE001 — 对账出错不拖垮这一拍，下一拍再看
            logger.warning("registry sync failed: %s", name, exc_info=True)
            done[name] = False
    return done
