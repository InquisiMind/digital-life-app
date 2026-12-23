"""CLI/子进程向引擎发生命周期事件的内部口子。

用途（zhp 2026-12-23 定向：desktopctl 转 CLI）：截图等命令跑在子进程里，
够不着 MCP 桥层的图片回流（mcp_tools._reflow_tool_image 只挂在 MCP 调用口）。
这里给它们同一个口子——POST kind+payload，master 进程内 emit_event，
防抖/叫醒决策全走事件队列既有逻辑。与 /internal/voice/push_event（语音
hub 的展示事件）不同：这条进的是生命周期事件总线。
"""
from __future__ import annotations

from aiohttp import web


async def _handle_internal_emit(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "bad json"}, status=400)
    iid = str((data or {}).get("instance") or "").strip()
    kind = str((data or {}).get("kind") or "").strip()
    payload = (data or {}).get("payload") or {}
    if not iid or not kind or not isinstance(payload, dict):
        return web.json_response({"ok": False, "reason": "instance/kind required"},
                                 status=400)
    from domain.lifecycle.events import emit_event, set_instance_context

    set_instance_context(iid)
    try:
        event_id = emit_event(kind, payload, channel=f"instance:{iid}")
    except ValueError as exc:   # 未注册 kind 等——CLI 侧照原样转告
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    except Exception as exc:
        import logging as _log

        _log.getLogger(__name__).warning("internal emit failed iid=%s kind=%s: %s",
                                         iid, kind, exc)
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    return web.json_response({"ok": True, "event_id": event_id})


def add_internal_event_routes(app: web.Application) -> None:
    app.router.add_post("/internal/events/emit", _handle_internal_emit)
