"""FastMCP 服务：行动工具（居民）+ 建镇工具（建镇助手）+ 页面路由。

调用者身份：引擎随 MCP 调用转发 X-DL-Instance 头（FR-046），本文件用
几行的 ASGI 中间件把头读进 contextvar——工具处理时取 `current_caller()`。
模型不填写身份、也伪造不了。

建镇工具（draft/init/list/status/reset/restart/dissolve/pause/resume/speed）
不在居民白名单里，是给建镇助手（无白名单实例）用的。
"""

from __future__ import annotations

import contextvars
import json
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

import town.config as config
import town.world.events as events
from town.engine import mcp_register, provision
from town.service import TownError, TownService
from town.store import Store

logger = logging.getLogger("town.mcp")

_caller_var: contextvars.ContextVar[str] = contextvars.ContextVar("town_caller", default="")

mcp = FastMCP("town")
_service: TownService | None = None


def service() -> TownService:
    global _service
    if _service is None:
        _service = TownService(Store(config.db_path()))
    return _service


def current_caller() -> str:
    """本次工具调用的调用者实例 id（X-DL-Instance，引擎注入）。"""
    return _caller_var.get()


class _CallerMiddleware:
    """把 X-DL-Instance 头读进 contextvar 的极薄 ASGI 中间件。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            _caller_var.set(headers.get("x-dl-instance", ""))
        await self.app(scope, receive, send)


def _ok(data: Any) -> str:
    return json.dumps({"ok": True, **(data if isinstance(data, dict) else {"result": data})},
                      ensure_ascii=False)


def _err(exc: Exception) -> str:
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


# ── 居民行动工具（FR-026~FR-031；白名单收窄后仅居民可见） ──


@mcp.tool(description="看与听：所在、时间、周围的人、此刻听到的话（听不清会标注，走近才能听清）、你的身体与情绪。")
def look() -> str:
    try:
        return _ok({"scene": service().tool_look(current_caller())})
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="走：去某个地点（place=地点名，如 广场/酒馆），或凑近某人（near=人名）。相邻即到；远路会花掉这个时段。听不清就走近。")
def go(place: str = "", near: str = "") -> str:
    try:
        return _ok({"result": service().tool_go(current_caller(), place, near)})
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="发言：对镇上的人说话。mode：normal 平常 / whisper 压低声音（只有 to 指定的人听得清）/ shout 喊给全场。")
def say(text: str, mode: str = "normal", to: str = "") -> str:
    try:
        return _ok({"result": service().tool_say(current_caller(), text, mode, to)})
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="做事：你的专项动作（练剑/打铁/祷告/打猎/走私……见人格）。action_id=动作 id；对抗用 action_id=attack 且 target=对方名字（须同地）。")
def do(action_id: str, target: str = "") -> str:
    try:
        return _ok({"result": service().tool_do(current_caller(), action_id, target)})
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="给：把东西（thing）或钱（amount，枚金币）给某人（to，须同地）。")
def give(thing: str = "", to: str = "", amount: int = 0) -> str:
    try:
        return _ok({"result": service().tool_give(current_caller(), thing, to, amount)})
    except TownError as exc:
        return _err(exc)


# ── 建镇工具（给建镇助手；US1/US2/US4/US5） ──


@mcp.tool(description="一句话建世界：draft(sentence, count) 生成世界规格草稿（可手改）。例：draft('建一个勇者小镇', 8)")
def draft(sentence: str, count: int = 8) -> str:
    try:
        return _ok(service().draft(sentence, int(count)))
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="采用内置世界「勇者小镇·曦望镇」（不需要模型凭据，可直接 init）。")
def use_builtin_world() -> str:
    try:
        return _ok(service().load_builtin())
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="初始化世界：按当前规格批量创建居民实例并启动世界。builder=你的实例名（用于复制模型密钥）；spec_id 给出时先重新采用该规格文件（手改后生效）。")
def init(builder: str = "", spec_id: str = "") -> str:
    try:
        if spec_id:
            service().adopt_spec_file(spec_id)
        caller = builder or current_caller()
        result = service().init_world(caller)
        service().store.kv_set("builder", caller)   # 页面 restart 时找回建镇者
        return _ok(result)
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="小镇状态一览：阶段、世界值、居民、时钟。")
def status() -> str:
    try:
        return _ok(service().page_state(director=True))
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="暂停小镇时钟（暂停期不产生任何时段事件）。")
def pause() -> str:
    try:
        return _ok(service().pause())
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="继续小镇时钟（从暂停处接着走）。")
def resume() -> str:
    try:
        return _ok(service().resume())
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="调速：speed 倍率（2=快一倍，0.5=慢一半）。")
def set_speed(speed: float) -> str:
    try:
        return _ok(service().set_speed(float(speed)))
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="重置世界：世界值与事件回初始，居民与其记忆保留。")
def reset() -> str:
    try:
        return _ok(service().reset())
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="重开一局：居民全部重建（记忆清零），世界回初始。builder=你的实例名。")
def restart(builder: str = "") -> str:
    try:
        return _ok(service().restart(builder or current_caller()))
    except TownError as exc:
        return _err(exc)


@mcp.tool(description="解散小镇：先存档全部居民，再批量停止并删除。confirm 必须为 true。")
def dissolve(confirm: bool = False) -> str:
    if not confirm:
        return _err(TownError("解散不可逆。请 confirm=true 再执行（会先存档）"))
    try:
        return _ok(service().dissolve())
    except TownError as exc:
        return _err(exc)


# ── 页面路由（挂在同一端口；FR-042/043） ──


@mcp.custom_route("/", methods=["GET"])
async def _page(request):
    from starlette.responses import FileResponse

    return FileResponse(str(config.MODULE_DIR / "town" / "static" / "index.html"))


@mcp.custom_route("/api/town/state", methods=["GET"])
async def _state(request):
    from starlette.responses import JSONResponse

    director = (request.query_params.get("director") or "").lower() in ("1", "true")
    return JSONResponse(service().page_state(director))


@mcp.custom_route("/api/town/feed", methods=["GET"])
async def _feed(request):
    from starlette.responses import JSONResponse

    since = int(request.query_params.get("since") or 0)
    return JSONResponse(service().feed(since))


@mcp.custom_route("/api/town/user", methods=["POST"])
async def _user_enter(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
        return JSONResponse(service().user_enter(
            str(body.get("name") or ""), str(body.get("identity") or "")))
    except TownError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@mcp.custom_route("/api/town/user/say", methods=["POST"])
async def _user_say(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
        return JSONResponse(service().user_say(
            str(body.get("text") or ""), str(body.get("mode") or "normal"),
            str(body.get("to") or "")))
    except TownError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@mcp.custom_route("/api/town/user/go", methods=["POST"])
async def _user_go(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
        return JSONResponse(service().user_move(str(body.get("place") or "")))
    except TownError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


# ── 页面控制条（FR-043；restart/dissolve 走页面时不需要模型在场） ──


def _control_route(name: str, fn):
    async def _handler(request):
        from starlette.responses import JSONResponse

        try:
            return JSONResponse(fn())
        except TownError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _handler.__name__ = f"_control_{name}"
    return mcp.custom_route(f"/api/town/{name}", methods=["POST"])(_handler)


def _page_restart() -> dict:
    builder = service().store.kv_get("builder") or current_caller()
    if not builder:
        raise TownError("不知道建镇助手是谁——请用建镇工具 restart")
    return service().restart(builder)


_control_route("pause", service().pause)
_control_route("resume", service().resume)
_control_route("reset", service().reset)
_control_route("dissolve", service().dissolve)
_control_route("restart", _page_restart)


@mcp.custom_route("/api/town/speed", methods=["POST"])
async def _speed(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
        return JSONResponse(service().set_speed(float(body.get("speed") or 1.0)))
    except TownError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


def build_app():
    """ASGI app：中间件读调用者身份 → FastMCP（页面 + /mcp）。"""
    return _CallerMiddleware(mcp.streamable_http_app())


def register_with_engine(port: int) -> None:
    """启动前的幂等登记：模块 + 事件类型 + MCP server。"""
    mcp_register.ensure_module()
    mcp_register.ensure_mcp_server(port)
