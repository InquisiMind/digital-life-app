"""生态模块 HTTP 面 — 管理端点 + 事件网关（G1）+ 从目录安装（G4）。

specs/ecosystem-module-mechanism.md §1/§3 的落点。两类入口、两套凭据：

- 网关 ``/module-gateway/v1/events``：Bearer 模块 token 硬鉴权，
  校验链 = token → 启用 → 授权书 → 限速 → 类型已注册 → payload schema → emit。
  ``instance: "*"`` 送给全部订阅了该事件类型的活跃实例（模块不必记实例编号）；
  不填保持原行为（第一个活跃实例）。
- 管理面 ``/api/modules/*``：系统管理面职责（nginx 访问码/本地壳保护），
  本层不重复设防——与 /api/system/* 同一信任边界。
  - ``preview`` / ``install``：读一个模块目录（module.yaml），先看授权项再装；
  - 启停开关、令牌轮换/撤销、业务参数保存都联动监督器——托管进程的状态只在
    引擎主进程内存里，页面和命令行一律走这里，不直接改登记表文件。

网关是模块唯一的"发言权"出口：模块只能提交授权书内的事件，
行动权（工具/外部通道）永远在 agent 侧（§1.5 特权分离）。
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

from infrastructure.module_store import STORE

logger = logging.getLogger("digital_life.module_api")

GATEWAY_PREFIX = "/module-gateway/v1"
MODULES_API_PREFIX = "/api/modules"
# 网关 body.instance 的广播写法：收件人 = 订阅了该事件类型的全部活跃实例
BROADCAST_INSTANCE = "*"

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


def broadcast_targets(type_id: str) -> list[str]:
    """instance="*" 的收件人：活跃实例里订阅了该事件类型的（与入队闸同一判定）。"""
    from domain.lifecycle.events import instance_subscribes
    from infrastructure.config import discover_active_instances

    try:
        ids = list(discover_active_instances())
    except Exception:
        logger.warning("discover_active_instances failed", exc_info=True)
        return []
    return [iid for iid in ids if instance_subscribes(type_id, iid)]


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


def _emit_for(type_id: str, payload: dict, instance: str) -> int:
    """在指定实例的上下文里 emit——防抖/订阅/风暴抑制/_wake_or_inject 全走基座既有链。

    两个上下文都要设（与 broadcast.py 同款）：set_instance_context 定 channel，
    set_current_instance_id 定 state.db 落点——master 进程里缺后者时 DB 路径
    退回 os.environ 的 DIGITAL_LIFE_INSTANCE_ID（init_instance 每建一个实例
    都覆写它），多实例投递会全部写进最后一个实例的库（006 小镇沙盒实测踩中）。
    """
    from domain.lifecycle.events import (
        emit_event, reset_instance_context, set_instance_context,
    )
    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    ctx = set_instance_context(instance)
    iid_token = set_current_instance_id(instance)
    try:
        return int(emit_event(type_id, payload) or 0)
    finally:
        reset_instance_context(ctx)
        reset_current_instance_id(iid_token)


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

    requested = str(body.get("instance") or "").strip()
    if requested == BROADCAST_INSTANCE:
        # 广播：每个订阅了的实例各入一条账；防抖合并（返回既有 event_id）也算送达
        targets = broadcast_targets(type_id)
        if not targets:
            return web.json_response({"ok": False, "error": "no_subscribed_instance"}, status=409)
        accepted: dict[str, int] = {}
        for iid in targets:
            try:
                event_id = await asyncio.to_thread(_emit_for, type_id, payload, iid)
            except Exception:
                logger.warning("GATEWAY_EMIT_FAILED instance=%s type=%s", iid, type_id, exc_info=True)
                event_id = 0
            if event_id:
                accepted[iid] = event_id
        if not accepted:
            return web.json_response({"ok": False, "error": "rejected_by_pipeline"}, status=409)
        logger.info("GATEWAY_EVENT_ACCEPTED module=%s type=%s instance=* delivered=%s",
                    record["id"], type_id, sorted(accepted))
        return web.json_response({
            "ok": True, "instance": BROADCAST_INSTANCE,
            "instances": sorted(accepted), "event_ids": accepted,
        }, status=201)

    instance = resolve_instance(requested or None)
    if instance is None:
        return web.json_response({"ok": False, "error": "no_active_instance"}, status=409)

    try:
        event_id = await asyncio.to_thread(_emit_for, type_id, payload, instance)
    except Exception:
        logger.warning("GATEWAY_EMIT_FAILED instance=%s type=%s", instance, type_id, exc_info=True)
        event_id = 0
    if not event_id:
        return web.json_response({"ok": False, "error": "rejected_by_pipeline"}, status=409)
    logger.info("GATEWAY_EVENT_ACCEPTED module=%s type=%s instance=%s event_id=%s",
                record["id"], type_id, instance, event_id)
    return web.json_response({"ok": True, "event_id": event_id, "instance": instance}, status=201)


# ────────────────────────────────────────────────────────────────────────────
# 管理面：监督器联动 + MCP 服务（安装/卸载共用）
# ────────────────────────────────────────────────────────────────────────────


async def _align_process(module_id: str, action: str = "reconcile") -> Optional[dict[str, Any]]:
    """监督器动作放线程池（停进程要等 SIGTERM 宽限，不能卡事件循环）；返回进程状态。"""
    from infrastructure.connector_supervisor import SUPERVISOR

    try:
        await asyncio.to_thread(getattr(SUPERVISOR, action), module_id)
    except Exception:
        logger.warning("supervisor %s failed: %s", action, module_id, exc_info=True)
    return SUPERVISOR.status().get(module_id)


def _process_state(module_id: str) -> Optional[dict[str, Any]]:
    from infrastructure.connector_supervisor import SUPERVISOR

    return SUPERVISOR.status().get(module_id)


def _declared_servers(record: dict[str, Any]) -> list[str]:
    """记录里随模块装的 MCP 服务名（引用型的 ref_only 不算——那是在别处配置的）。"""
    return [str(t.get("mcp")) for t in (record.get("tools") or []) if t.get("mcp") and not t.get("ref_only")]


def sync_module_mcp_servers(module_id: str, declared: list[dict[str, Any]]) -> list[str]:
    """让 local.yaml 的 mcp.servers 段与本模块声明一致，然后热载；返回给人看的提示。

    - 声明里的服务：整份写入（带 module=<id> 标记归属），同名旧配置被覆盖
    - 之前由本模块装、这次不再声明的：撤掉
    - 别人配置的同名服务不被"撤掉"逻辑波及（只认 module 标记）

    写后热载会同步枚举全部 server（与设置页保存 MCP 服务同一条路）。
    """
    from application.api.system_routes import _read_mcp_servers, _write_mcp_servers

    servers = _read_mcp_servers()
    owned = {name for name, cfg in servers.items() if cfg.get("module") == module_id}
    keep: set[str] = set()
    for srv in declared:
        if srv.get("ref_only"):
            continue  # 只是引用别处配置好的服务，不归本模块写
        name = str(srv["mcp"])
        cfg = {k: v for k, v in srv.items() if k not in ("mcp", "ref_only")}
        cfg["module"] = module_id
        servers[name] = cfg
        keep.add(name)
    stale = owned - keep
    for name in stale:
        servers.pop(name, None)
    if not declared and not stale:
        return []
    _write_mcp_servers(servers)
    from interfaces.tools.mcp_tools import reload_mcp_tools

    result = reload_mcp_tools()
    notes = [f"已写入 MCP 服务：{', '.join(sorted(keep))}"] if keep else []
    if stale:
        notes.append(f"已移除不再声明的 MCP 服务：{', '.join(sorted(stale))}")
    for name in result.get("failed") or []:
        notes.append(f"MCP 服务 {name} 暂时连不上（工具未装载）；服务恢复后重新保存即可")
    return notes


def _tool_counts(servers: list[str]) -> dict[str, int]:
    """各 MCP 服务在引擎里已注册的工具数（按 mcp_<server>_ 前缀数）。"""
    if not servers:
        return {}
    try:
        from interfaces.tools import ensure_loaded
        from interfaces.tools.registry import registry

        ensure_loaded()
        names = registry.get_all_tool_names()
    except Exception:
        return {}
    return {s: sum(1 for n in names if n.startswith(f"mcp_{s}_")) for s in servers}


# ────────────────────────────────────────────────────────────────────────────
# 管理面：查询
# ────────────────────────────────────────────────────────────────────────────


def _module_skills(record: dict[str, Any]) -> list[str]:
    """模块捆绑的技能名（<来源目录>/skills/<name>/SKILL.md）。"""
    source = str(record.get("source_dir") or "")
    if not source:
        return []
    skills_dir = Path(source) / "skills"
    if not skills_dir.is_dir():
        return []
    return sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md"))


async def handle_list_modules(request: web.Request) -> web.Response:
    modules = []
    for rec in STORE.list():
        servers = _declared_servers(rec)
        modules.append({
            **rec,
            "process": _process_state(rec["id"]),
            "tool_counts": _tool_counts(servers),
            "skills": _module_skills(rec),
        })
    return web.json_response({"ok": True, "modules": modules})


async def handle_discover_modules(request: web.Request) -> web.Response:
    """GET /api/modules/discover —— 本机自带模块目录（<项目根>/modules/*/module.yaml）。

    给「从目录安装」当候选清单，省得手敲路径。只认带 module.yaml 的目录；
    声明读不通的也列出来并带上原因，作者一眼能看到自己写错了什么。
    """
    from infrastructure.config import get_project_root
    from infrastructure.module_manifest import ManifestError, load_manifest

    base = get_project_root() / "modules"
    found: list[dict[str, Any]] = []
    if base.is_dir():
        for child in sorted(base.iterdir()):
            if not child.is_dir() or not (child / "module.yaml").is_file():
                continue
            try:
                manifest = load_manifest(child)
                found.append({
                    "id": manifest["id"], "dir": manifest["dir"], "name": manifest["name"],
                    "version": manifest["version"], "description": manifest["description"],
                    "run_mode": str((manifest.get("runtime") or {}).get("run_mode") or ""),
                    "installed": STORE.get(manifest["id"]) is not None,
                    "error": "",
                })
            except ManifestError as exc:
                found.append({
                    "id": child.name, "dir": str(child.resolve()), "name": child.name,
                    "version": "", "description": "", "run_mode": "", "installed": False,
                    "error": str(exc),
                })
    return web.json_response({"ok": True, "base_dir": str(base), "modules": found})


async def handle_module_logs(request: web.Request) -> web.Response:
    """GET /api/modules/{mid}/logs —— 托管进程输出尾部（config/module_data/<id>/connector.log）。"""
    from infrastructure.connector_supervisor import tail_connector_log

    mid = request.match_info["mid"]
    rec = STORE.get(mid)
    if rec is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({
        "ok": True, "log": tail_connector_log(mid), "process": _process_state(mid),
        "run_mode": str(((rec.get("runtime") or {}).get("run_mode")) or ""),  # 托管的没有进程 = 开关关着
    })


# ────────────────────────────────────────────────────────────────────────────
# 管理面：从目录安装
# ────────────────────────────────────────────────────────────────────────────


async def _request_dir(request: web.Request) -> Optional[str]:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return None
    path = str(body.get("path") or body.get("dir") or "").strip()
    return path or None


def _manifest_view(manifest: dict[str, Any]) -> dict[str, Any]:
    """预览给用户看的授权项：声明本身 + 安装会带来的后果（覆盖谁、是否立即拉起）。"""
    from application.api.system_routes import _read_mcp_servers

    warnings = list(manifest.get("warnings") or [])
    existing = STORE.get(manifest["id"])
    declared = [t for t in manifest.get("tools") or [] if not t.get("ref_only")]
    if declared:
        current = _read_mcp_servers()
        takeover = [t["mcp"] for t in declared
                    if t["mcp"] in current and current[t["mcp"]].get("module") != manifest["id"]]
        if takeover:
            warnings.append("将覆盖已有的同名 MCP 服务：" + "、".join(takeover))
    runtime = manifest.get("runtime") or {}
    return {
        **manifest,
        "warnings": warnings,
        "installed": existing is not None,
        "installed_version": str((existing or {}).get("version") or ""),
        "server_count": len(declared),
        "launch_now": runtime.get("run_mode") == "managed" and (existing is None or bool(existing.get("enabled"))),
    }


async def handle_preview_module(request: web.Request) -> web.Response:
    """POST /api/modules/preview {path} —— 只读声明并校验，不落任何东西。"""
    from infrastructure.module_manifest import ManifestError, load_manifest

    path = await _request_dir(request)
    if not path:
        return web.json_response({"ok": False, "error": "path_required"}, status=400)
    try:
        manifest = load_manifest(path)
    except ManifestError as exc:
        return web.json_response({"ok": False, "error": str(exc), "errors": exc.errors}, status=400)
    return web.json_response({"ok": True, "manifest": _manifest_view(manifest)})


async def handle_install_module(request: web.Request) -> web.Response:
    """POST /api/modules/install {path} —— 一个入口装完（§0.5 对接标准）。

    读声明 → 登记或更新（重装=更新声明，令牌不换）→ 凭据落盘 → 事件类型入注册表
    → 声明的 MCP 服务写配置并热载 → 托管且启用则立即拉起。
    捆绑技能不用装：技能查找链直接读登记表里的来源目录（interfaces/skills）。
    """
    from infrastructure.connector_supervisor import default_gateway_url
    from infrastructure.module_manifest import ManifestError, load_manifest
    from infrastructure.module_store import module_data_dir

    path = await _request_dir(request)
    if not path:
        return web.json_response({"ok": False, "error": "path_required"}, status=400)
    try:
        manifest = load_manifest(path)
    except ManifestError as exc:
        return web.json_response({"ok": False, "error": str(exc), "errors": exc.errors}, status=400)

    module_id = manifest["id"]
    notes = list(manifest.get("warnings") or [])
    previous = STORE.get(module_id)
    try:
        result = STORE.upsert(manifest)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    # 事件类型并入注册表（G2 桥）——失败不回滚安装（类型可补注册）
    try:
        register_module_events(module_id, manifest["events"])
    except Exception:
        notes.append("事件类型登记失败：该模块的事件暂不会被接受，重新安装可重试")
        logger.warning("module event registration failed: %s", module_id, exc_info=True)

    if result["token"]:
        STORE.write_connection(module_id, result["token"], default_gateway_url())
    elif STORE.has_token(module_id) and not (module_data_dir(module_id) / "connection.json").is_file():
        notes.append("凭据文件缺失（令牌明文无法找回）：轮换一次令牌，托管进程才能拉起")

    try:
        notes.extend(sync_module_mcp_servers(module_id, [
            t for t in (result["record"].get("tools") or [])]))
    except Exception:
        notes.append("MCP 服务写入失败：检查引擎日志后重新安装")
        logger.warning("module mcp servers sync failed: %s", module_id, exc_info=True)

    # 托管且启用 → 立即拉起；在跑的进程不动，除非启动命令变了（那就重启换新命令）
    action = "reconcile"
    if previous and previous.get("enabled") and \
            (previous.get("runtime") or {}).get("run") != (result["record"].get("runtime") or {}).get("run"):
        action = "restart"
        notes.append("启动命令变了：托管进程已按新命令重启")
    process = await _align_process(module_id, action)
    logger.info("MODULE_INSTALLED_FROM_DIR id=%s created=%s process=%s",
                module_id, result["created"], (process or {}).get("state"))
    return web.json_response({
        "ok": True,
        "module_id": module_id,
        "created": result["created"],
        "token": result["token"],  # 明文仅首次安装出现一次
        "record": STORE.get(module_id),
        "process": process,
        "notes": notes,
    }, status=201 if result["created"] else 200)


# ────────────────────────────────────────────────────────────────────────────
# 管理面：登记 / 启停 / 令牌 / 业务参数 / 删除
# ────────────────────────────────────────────────────────────────────────────


async def handle_register_module(request: web.Request) -> web.Response:
    """POST /api/modules —— 手工登记（名字 + 授权书）。从目录装走 /install。"""
    from infrastructure.connector_supervisor import default_gateway_url

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    name = str(body.get("name") or "").strip()
    events = body.get("events")
    if not name or not isinstance(events, list):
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

    try:
        STORE.write_connection(result["module_id"], result["token"], default_gateway_url())
    except Exception:
        logger.warning("connection.json write failed: %s", result["module_id"], exc_info=True)
    process = await _align_process(result["module_id"])

    return web.json_response({
        "ok": True,
        "module_id": result["module_id"],
        "token": result["token"],  # 明文仅此一次
        "record": result["record"],
        "process": process,
    }, status=201)


async def handle_delete_module(request: web.Request) -> web.Response:
    """DELETE /api/modules/{mid} —— 卸载（2026-11-10 zhp：可删可管）。

    顺序：先停托管进程（之后它再上报就是 401）→ 撤掉本模块声明的 MCP 服务 →
    清凭据 → 记录移除（token 即时失效，授权书/启停态一并消失）→ 注销事件类型 →
    清数据目录。引用型的 MCP 服务（在别处配置的）不动。
    """
    mid = request.match_info["mid"]
    rec = STORE.get(mid)
    if rec is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    await _align_process(mid, "forget")
    try:
        sync_module_mcp_servers(mid, [])
    except Exception:
        logger.warning("module mcp servers cleanup failed: %s", mid, exc_info=True)
    STORE.clear_connection(mid)
    if not STORE.delete(mid):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    try:
        from domain.lifecycle.event_registry import unregister_module_events

        unregister_module_events(mid)
    except Exception:
        logger.warning("module event types cleanup failed: %s", mid, exc_info=True)
    try:
        from infrastructure.module_store import module_data_dir

        shutil.rmtree(module_data_dir(mid), ignore_errors=True)
    except Exception:
        logger.warning("module data dir cleanup failed: %s", mid, exc_info=True)
    return web.json_response({"ok": True})


async def handle_rotate_token(request: web.Request) -> web.Response:
    from infrastructure.connector_supervisor import default_gateway_url

    mid = request.match_info["mid"]
    token = STORE.rotate(mid)
    if token is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    try:
        STORE.write_connection(mid, token, default_gateway_url())
    except Exception:
        logger.warning("connection.json write failed: %s", mid, exc_info=True)
    # 托管中的进程重启换凭据；撤销后轮换 = 重新具备拉起条件，一并按登记表对齐
    process = await _align_process(mid, "restart")
    return web.json_response({"ok": True, "token": token, "process": process})  # 明文仅此一次


async def handle_restart_module(request: web.Request) -> web.Response:
    """POST /api/modules/{mid}/restart —— 重启托管进程（熔断后复位、改了模块代码后重载）。

    自管/纯声明模块没有进程可重启，返回进程状态空。
    """
    mid = request.match_info["mid"]
    if STORE.get(mid) is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    process = await _align_process(mid, "restart")
    return web.json_response({"ok": True, "process": process})


async def handle_revoke_token(request: web.Request) -> web.Response:
    mid = request.match_info["mid"]
    if not STORE.revoke(mid):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    STORE.clear_connection(mid)
    # 没有凭据的托管进程没有存在意义：对齐登记表 = 停掉并交还监督器
    process = await _align_process(mid)
    return web.json_response({"ok": True, "process": process})


async def handle_patch_module(request: web.Request) -> web.Response:
    """PATCH /api/modules/{mid} {enabled?, add_events?}。

    enabled 是模块的总闸，也是托管进程的启停开关：关 = 停进程、网关拒收它的事件；
    开 = 按登记表重新拉起。自管/纯声明模块的开关只管网关。
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    rec = STORE.get(request.match_info["mid"])
    if rec is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    process = _process_state(rec["id"])
    if isinstance(body.get("enabled"), bool):
        STORE.set_enabled(rec["id"], body["enabled"])
        process = await _align_process(rec["id"])
    if isinstance(body.get("add_events"), list) and body["add_events"]:
        try:
            STORE.update_events(rec["id"], [str(e) for e in body["add_events"] if e])
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        try:
            register_module_events(rec["id"], [str(e) for e in body["add_events"] if e])
        except Exception:
            logger.warning("module event type registration failed: %s", rec["id"], exc_info=True)
    return web.json_response({"ok": True, "record": STORE.get(rec["id"]), "process": process})


async def handle_get_config(request: web.Request) -> web.Response:
    config = STORE.get_config(request.match_info["mid"])
    if config is None:
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    return web.json_response({"ok": True, "config": config})


async def handle_put_config(request: web.Request) -> web.Response:
    """PUT /api/modules/{mid}/config {config} —— 业务参数：登记表 + 数据目录 config.json。

    模块进程读的是 <数据目录>/config.json，所以托管中的进程要重启一次才生效。
    """
    mid = request.match_info["mid"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    if not isinstance(body.get("config"), dict):
        return web.json_response({"ok": False, "error": "config_object_required"}, status=400)
    previous = STORE.get_config(mid)
    if not STORE.set_config(mid, body["config"]):
        return web.json_response({"ok": False, "error": "not_found"}, status=404)
    try:
        STORE.write_config_file(mid, body["config"])
    except Exception:
        logger.warning("config.json write failed: %s", mid, exc_info=True)
    if previous == body["config"]:
        process = _process_state(mid)
    else:
        process = await _align_process(mid, "restart")
    return web.json_response({"ok": True, "process": process})


# ────────────────────────────────────────────────────────────────────────────
# 注册入口
# ────────────────────────────────────────────────────────────────────────────


def add_module_routes(app: web.Application) -> None:
    """挂载网关 + 管理面（master HTTP server 启动时调用一次）。"""
    app.router.add_post(f"{GATEWAY_PREFIX}/events", handle_gateway_event)
    app.router.add_get(MODULES_API_PREFIX, handle_list_modules)
    app.router.add_get(f"{MODULES_API_PREFIX}/discover", handle_discover_modules)
    app.router.add_post(MODULES_API_PREFIX, handle_register_module)
    app.router.add_post(f"{MODULES_API_PREFIX}/preview", handle_preview_module)
    app.router.add_post(f"{MODULES_API_PREFIX}/install", handle_install_module)
    app.router.add_delete(f"{MODULES_API_PREFIX}/{{mid}}", handle_delete_module)
    app.router.add_post(f"{MODULES_API_PREFIX}/{{mid}}/rotate", handle_rotate_token)
    app.router.add_post(f"{MODULES_API_PREFIX}/{{mid}}/revoke", handle_revoke_token)
    app.router.add_post(f"{MODULES_API_PREFIX}/{{mid}}/restart", handle_restart_module)
    app.router.add_patch(f"{MODULES_API_PREFIX}/{{mid}}", handle_patch_module)
    app.router.add_get(f"{MODULES_API_PREFIX}/{{mid}}/config", handle_get_config)
    app.router.add_put(f"{MODULES_API_PREFIX}/{{mid}}/config", handle_put_config)
    app.router.add_get(f"{MODULES_API_PREFIX}/{{mid}}/logs", handle_module_logs)
