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
    # 落库与叫醒读的是 config 层自己的 ContextVar（get_app_instance_id，
    # registry-first 兜底）——events 的 channel var 管不到它。两层都得设，
    # 否则非兜底实例的事件写进别人库（2026-12-24 实锤：给小满发的消息落进
    # 操作员的 state.db，channel 还被拼成双份）。
    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    tok = set_current_instance_id(iid)
    try:
        # channel 不传——emit_event 从上下文推 instance:{iid}（与 cron 同款形状）；
        # 显式传会被拼成 instance:X/instance:X
        event_id = emit_event(kind, payload)
    except ValueError as exc:   # 未注册 kind 等——CLI 侧照原样转告
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    except Exception as exc:
        import logging as _log

        _log.getLogger(__name__).warning("internal emit failed iid=%s kind=%s: %s",
                                         iid, kind, exc)
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset_current_instance_id(tok)
    return web.json_response({"ok": True, "event_id": event_id})


def add_internal_event_routes(app: web.Application) -> None:
    app.router.add_post("/internal/events/emit", _handle_internal_emit)
