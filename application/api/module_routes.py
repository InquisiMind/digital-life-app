"""生态模块 HTTP 面 — 管理端点 + 事件网关（G1）。

specs/ecosystem-module-mechanism.md §1/§3 的落点。两类入口、两套凭据：

- 网关 ``/module-gateway/v1/events``：Bearer 模块 token 硬鉴权，
  校验链 = token → 启用 → 授权书 → 限速 → 类型已注册 → payload schema → emit。
- 管理面 ``/api/modules/*``：系统管理面职责（nginx 访问码/本地壳保护），
  本层不重复设防——与 /api/system/* 同一信任边界。

网关是模块唯一的"发言权"出口：模块只能提交授权书内的事件，
行动权（工具/外部通道）永远在 agent 侧（§1.5 特权分离）。
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any, Optional

from aiohttp import web

from infrastructure.module_store import STORE

logger = logging.getLogger("digital_life.module_api")

GATEWAY_PREFIX = "/module-gateway/v1"
MODULES_API_PREFIX = "/api/modules"

_RATE_WINDOWS: dict[str, deque] = {}


# ────────────────────────────────────────────────────────────────────────────
# 校验链的环（独立成函数：可单测，不依赖 HTTP）
# ────────────────────────────────────────────────────────────────────────────


def check_payload_schema(schema: dict, payload: dict) -> list[str]:
    """按事件类型的 payload_schema 校验 payload，返回错误列表（空=通过）。

    schema 值形如 "string"/"integer"/"number"/"boolean"，带 "?" 后缀表示可选
    （如 "brief?"，与 teamwork events.yaml 约定一致）。未知键放行（前向兼容）。
    """
    errors: list[str] = []
    payload = payload or {}
    for key, spec in (schema or {}).items():
        optional = isinstance(spec, str) and spec.endswith("?")
        expected = str(spec).rstrip("?") if isinstance(spec, str) else None
        if key not in payload or payload[key] is None:
            if not optional:
                errors.append(f"missing required field: {key}")
            continue
        value = payload[key]
        if expected == "string" and not isinstance(value, str):
            errors.append(f"field {key} must be string")
        elif expected == "boolean" and not isinstance(value, bool):
            errors.append(f"field {key} must be boolean")
        elif expected == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            errors.append(f"field {key} must be integer")
        elif expected == "number" and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            errors.append(f"field {key} must be number")
    return errors


def check_rate_limit(module_id: str, limit: int, *, now: Optional[float] = None) -> bool:
    """60s 滑窗限速：True=放行。内存态（重启归零，网关场景可接受）。"""
    now = now if now is not None else time.monotonic()
    window = _RATE_WINDOWS.setdefault(module_id, deque())
    while window and window[0] <= now - 60.0:
        window.popleft()
    if len(window) >= limit:
        return False
    window.append(now)
    return True


def resolve_instance(instance: Optional[str]) -> Optional[str]:
    """定位目标实例：显式 id/前缀匹配；缺省=第一个活跃实例。找不到返回 None。"""
    from infrastructure.config import discover_active_instances

    try:
        ids = list(discover_active_instances())
    except Exception:
        logger.warning("discover_active_instances failed", exc_info=True)
        return None
    if instance:
        for iid in ids:
            if iid == instance or iid.startswith(instance):
                return iid
        return None
    return ids[0] if ids else None


def register_module_events(module_id: str, events: list[Any]) -> None:
    """把模块声明的事件类型并入注册表并持久化（G2 桥）。

    events 支持 ["stock.price_alert"] 或 [{id, display_name?, payload_schema?,
    wake_prompt?, priority?, debounce_window_s?}] 两种形态。
    """
    from domain.lifecycle.event_registry import register_module_event_type

    for ev in events:
        if isinstance(ev, str):
            type_id, cfg = ev, {}
        elif isinstance(ev, dict):
            type_id = ev.get("id", "")
            cfg = {k: v for k, v in ev.items() if k != "id"}
        else:
            continue
        if not type_id:
            continue
        cfg.setdefault("trigger_type", "condition")
        cfg.setdefault("display_name", type_id.rsplit(".", 1)[-1])
        register_module_event_type(type_id, cfg)


# ────────────────────────────────────────────────────────────────────────────
# 网关：模块唯一的发言权出口
# ────────────────────────────────────────────────────────────────────────────


def _bearer_token(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip()
    return ""


async def handle_gateway_event(request: web.Request) -> web.Response:
    token = _bearer_token(request)
    record = STORE.verify_token(token)
    if record is None:
        return web.json_response({"ok": False, "error": "invalid_token"}, status=401)
    if not STORE.is_enabled(record):
        return web.json_response({"ok": False, "error": "module_disabled"}, status=403)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    type_id = str(body.get("type") or "")
    payload = body.get("payload")
    if not type_id:
        return web.json_response({"ok": False, "error": "missing_type"}, status=400)
    if not isinstance(payload, dict):
        payload = {}

    if not STORE.authorize_emit(record, type_id):
        logger.warning(
            "GATEWAY_FORBIDDEN module=%s type=%s (not in grant %s)",
            record["id"], type_id, record.get("events"),
        )
        return web.json_response(
            {"ok": False, "error": "type_not_authorized", "grant": record.get("events")}, status=403
        )

    if not check_rate_limit(record["id"], STORE.rate_limit_of(record)):
        return web.json_response({"ok": False, "error": "rate_limited"}, status=429)

    from domain.lifecycle.event_registry import get_event_type

    definition = get_event_type(type_id)
    if definition is None:
        return web.json_response({"ok": False, "error": "unknown_type"}, status=404)
    errors = check_payload_schema(dict(definition.payload_schema or {}), payload)
    if errors:
        return web.json_response({"ok": False, "error": "payload_invalid", "errors": errors}, status=422)

    instance = resolve_instance(body.get("instance") or None)
    if instance is None:
        return web.json_response({"ok": False, "error": "no_active_instance"}, status=409)

    # 实例上下文染色后 emit——防抖/订阅/风暴抑制/_wake_or_inject 全走基座既有链。
    # 两个上下文都要设（与 broadcast.py 同款）：set_instance_context 定 channel，
    # set_current_instance_id 定 state.db 落点——master 进程里缺后者时 DB 路径
    # 退回 os.environ 的 DIGITAL_LIFE_INSTANCE_ID（init_instance 每建一个实例
    # 都覆写它），多实例投递会全部写进最后一个实例的库（006 小镇沙盒实测踩中）。
    from domain.lifecycle.events import (
        emit_event, reset_instance_context, set_instance_context,
    )
    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    ctx = set_instance_context(instance)
    iid_token = set_current_instance_id(instance)
    try:
        event_id = emit_event(type_id, payload)
    finally:
        reset_instance_context(ctx)
        reset_current_instance_id(iid_token)

    if not event_id:
        return web.json_response({"ok": False, "error": "rejected_by_pipeline"}, status=409)
    logger.info("GATEWAY_EVENT_ACCEPTED module=%s type=%s instance=%s event_id=%s",
                record["id"], type_id, instance, event_id)
    return web.json_response({"ok": True, "event_id": event_id, "instance": instance}, status=201)


# ────────────────────────────────────────────────────────────────────────────
# 管理面
# ────────────────────────────────────────────────────────────────────────────


async def handle_list_modules(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "modules": STORE.list()})


async def handle_register_module(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    name = str(body.get("name") or "").strip()
    events = body.get("events")
    if not name or not isinstance(events, list) or not events:
        return web.json_response({"ok": False, "error": "name_and_events_required"}, status=400)
    try:
        result = STORE.register(
            name,
            [str(e) if isinstance(e, str) else str(e.get("id", "")) for e in events if e],
            author=str(body.get("author") or ""),
            version=str(body.get("version") or "1.0.0"),
            description=str(body.get("description") or ""),
            config_schema=body.get("config_schema") or [],
            runtime=body.get("runtime") or {},
            rate_limit=int(body.get("rate_limit") or 60),
        )
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    # 事件类型并入注册表（G2 桥）——失败不回滚注册（类型可补注册）
    try:
        register_module_events(result["module_id"], events)
    except Exception:
        logger.warning("module event registration failed: %s", result["module_id"], exc_info=True)

    return web.json_response({
        "ok": True,
        "module_id": result["module_id"],
        "token": result["token"],  # 明文仅此一次
        "record": result["record"],
    }, status=201)


async def handle_delete_module(request: web.Request) -> web.Response:
    """DELETE /api/modules/{mid} —— 删除模块注册（2026-11-10 zhp：可删可管）。

    记录移除=token 即时失效；该模块的事件类型一并注销（持久层同清）。
    外部模块进程下次上报将 401，自行停止——引擎不主动杀外部进程。
    """
    mid = request.match_info["mid"]
    if not STORE.delete(mid):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    try:
        from domain.lifecycle.event_registry import unregister_module_events

        unregister_module_events(mid)
    except Exception:
        logger.warning("module event types cleanup failed: %s", mid, exc_info=True)
    return web.json_response({"ok": True})


async def handle_rotate_token(request: web.Request) -> web.Response:
    token = STORE.rotate(request.match_info["mid"])
    if token is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({"ok": True, "token": token})  # 明文仅此一次


async def handle_revoke_token(request: web.Request) -> web.Response:
    if not STORE.revoke(request.match_info["mid"]):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({"ok": True})


async def handle_patch_module(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    rec = STORE.get(request.match_info["mid"])
    if rec is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    if isinstance(body.get("enabled"), bool):
        STORE.set_enabled(rec["id"], body["enabled"])
    if isinstance(body.get("add_events"), list) and body["add_events"]:
        try:
            STORE.update_events(rec["id"], [str(e) for e in body["add_events"] if e])
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        try:
            register_module_events(rec["id"], [str(e) for e in body["add_events"] if e])
        except Exception:
            logger.warning("module event type registration failed: %s", rec["id"], exc_info=True)
    return web.json_response({"ok": True, "record": STORE.get(rec["id"])})


async def handle_get_config(request: web.Request) -> web.Response:
    config = STORE.get_config(request.match_info["mid"])
    if config is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({"ok": True, "config": config})


async def handle_put_config(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    if not isinstance(body.get("config"), dict):
        return web.json_response({"ok": False, "error": "config_object_required"}, status=400)
    if not STORE.set_config(request.match_info["mid"], body["config"]):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({"ok": True})


# ────────────────────────────────────────────────────────────────────────────
# 注册入口
# ────────────────────────────────────────────────────────────────────────────


def add_module_routes(app: web.Application) -> None:
    """挂载网关 + 管理面（master HTTP server 启动时调用一次）。"""
    app.router.add_post(f"{GATEWAY_PREFIX}/events", handle_gateway_event)
    app.router.add_get(MODULES_API_PREFIX, handle_list_modules)
    app.router.add_post(MODULES_API_PREFIX, handle_register_module)
    app.router.add_delete(f"{MODULES_API_PREFIX}/{{mid}}", handle_delete_module)
    app.router.add_post(f"{MODULES_API_PREFIX}/{{mid}}/rotate", handle_rotate_token)
    app.router.add_post(f"{MODULES_API_PREFIX}/{{mid}}/revoke", handle_revoke_token)
    app.router.add_patch(f"{MODULES_API_PREFIX}/{{mid}}", handle_patch_module)
    app.router.add_get(f"{MODULES_API_PREFIX}/{{mid}}/config", handle_get_config)
    app.router.add_put(f"{MODULES_API_PREFIX}/{{mid}}/config", handle_put_config)
