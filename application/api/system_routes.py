"""System-level HTTP API for the **global** management console.

这些 endpoint 跨实例：不带 employee_id prefix，不染 ContextVar。提供：
- 全局总览（所有实例状态聚合）：``GET /api/system/overview``
- 实例管理（卡片元数据 avatar/color/tagline）：``GET/PATCH /api/system/instances[/{iid}]``
- 项目（全局共享）：``GET /api/system/projects[?iid=...]``
- 共享能力 / 技能市场：``GET /api/system/skills`` + ``POST /api/system/skills/subscribe``
- 事件类型注册表（CRUD）：``GET/POST/PUT/DELETE /api/system/event-types``

所有写路径都打在全局文件 / 实例 app.yaml 上（不通过 ContextVar 染色）。
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml
from aiohttp import web

from domain.lifecycle.event_registry import list_event_types

from application.contracts import UseCaseResult
from infrastructure.config import (
    _load_registry,  # type: ignore[attr-defined]
    discover_active_instances,
    discover_instances,
    get_project_root,
    is_instance_active,
)

logger = logging.getLogger("digital_life.system_api")


SYSTEM_API_PREFIX = "/api/system"


# ────────────────────────────────────────────────────────────────────────────
# 注册入口
# ────────────────────────────────────────────────────────────────────────────


def add_system_routes(app: web.Application) -> None:
    """Mount all /api/system/* routes + SPA fallback on master's HTTP server."""
    app.router.add_get(f"{SYSTEM_API_PREFIX}/overview", _handle_overview)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/instances", _handle_instances)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/instances", _handle_create_instance)
    app.router.add_patch(f"{SYSTEM_API_PREFIX}/instances/{{iid}}", _handle_update_instance)
    app.router.add_delete(f"{SYSTEM_API_PREFIX}/instances/{{iid}}", _handle_delete_instance)
    # 实例搬家（2026-11-07 zhp 拍板基座能力）：压缩包生成 / 压缩包加载
    app.router.add_get(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/export", _handle_instance_export)
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/import", _handle_instance_import)
    # 后端代理 ClawBot 二维码页面（绕过 X-Frame-Options: DENY）
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/wechat-login/qrcode",
        _handle_wechat_qrcode,
    )
    app.router.add_get(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/wechat-login/status",
        _handle_wechat_login_status,
    )
    # 后端代理 ClawBot 二维码页面（绕过 X-Frame-Options: DENY）
    app.router.add_get(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/wechat-login/qr-page",
        _handle_wechat_qr_page,
    )
    # V6 微信全接管 (itchat Web 协议, 以用户身份拉全量消息)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/projects", _handle_projects)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/projects", _handle_create_project)
    app.router.add_delete(f"{SYSTEM_API_PREFIX}/projects/{{pid}}", _handle_delete_project)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/projects/{{pid}}", _handle_project_detail)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/projects/{{pid}}/tasks", _handle_project_tasks)

    # Affair 运维：reset blocked / abort stuck wake（schema-agnostic 一键解卡）
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/affairs/reset", _handle_reset_affair
    )
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/wakes/{{wake_id}}/abort",
        _handle_abort_wake,
    )
    # 敲门（2026-11-09 子代理回执快路）：worker 进程 emit 事件后经这里
    # 向实例执行进程发 SIGUSR2，打断巡队列等待拍——否则子代理 report 只能
    # 等 60s cron tick 兜底（zhp 实锤"比亚迪测试慢"根因）。
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/knock", _handle_knock_instance
    )

    # Gateway 运维
    app.router.add_post(f"{SYSTEM_API_PREFIX}/gateway/restart", _handle_gateway_restart)
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/instances/{{iid}}/active",
        _handle_toggle_instance_active,
    )
    app.router.add_get(f"{SYSTEM_API_PREFIX}/skills", _handle_skills_catalog)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/skills/subscribe", _handle_skill_subscribe)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/skills/toggle", _handle_skill_global_toggle)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/skills/content", _handle_skill_content)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/skills/reveal", _handle_skill_reveal)

    # 系统层注册（shared 层）：实例抽屉只订阅，注册/删除在系统设置页
    app.router.add_get(f"{SYSTEM_API_PREFIX}/skills/registry/{{name}}", _handle_registry_skill_get)
    app.router.add_put(f"{SYSTEM_API_PREFIX}/skills/registry/{{name}}", _handle_registry_skill_put)
    app.router.add_delete(
        f"{SYSTEM_API_PREFIX}/skills/registry/{{name}}", _handle_registry_skill_delete)
    app.router.add_post(
        f"{SYSTEM_API_PREFIX}/skills/registry/upload", _handle_registry_skill_upload)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/custom-tools", _handle_registry_tools_list)
    app.router.add_put(f"{SYSTEM_API_PREFIX}/custom-tools/{{name}}", _handle_registry_tool_put)
    app.router.add_delete(f"{SYSTEM_API_PREFIX}/custom-tools/{{name}}", _handle_registry_tool_delete)
    # MCP 服务注册（local.yaml mcp.servers 段的单一管理面；写后热载）
    # 注意：静态段 import 必须注册在 {name} 变量路由之前——aiohttp 先匹配
    # 到变量 resource 后方法不符会直接 405，不再尝试后续静态 resource
    app.router.add_get(f"{SYSTEM_API_PREFIX}/mcp-servers", _handle_mcp_servers_list)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/mcp-servers/import", _handle_mcp_servers_import)
    app.router.add_put(f"{SYSTEM_API_PREFIX}/mcp-servers/{{name}}", _handle_mcp_server_put)
    app.router.add_delete(f"{SYSTEM_API_PREFIX}/mcp-servers/{{name}}", _handle_mcp_server_delete)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/mcp-servers/{{name}}/test", _handle_mcp_server_test)
    # CLI 注册（local.yaml clis 段单一管理面；2026-12-02 CLI 接入管线：加 CLI=加配置零代码）
    app.router.add_get(f"{SYSTEM_API_PREFIX}/clis", _handle_clis_list)
    app.router.add_put(f"{SYSTEM_API_PREFIX}/clis/{{key}}", _handle_cli_put)
    app.router.add_delete(f"{SYSTEM_API_PREFIX}/clis/{{key}}", _handle_cli_delete)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/clis/{{key}}/install", _handle_cli_install)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/clis/auto-register", _handle_cli_auto_register)
    # 技能包外部源安装（技能 tab「从链接安装」）
    app.router.add_post(f"{SYSTEM_API_PREFIX}/skills/install", _handle_skill_install)
    # 飞书用户身份（Device Flow 授权引导；代替用户发消息等用户级 API 的闸门）
    app.router.add_post(f"{SYSTEM_API_PREFIX}/lark/auth/start", _handle_lark_auth_start)
    app.router.add_get(f"{SYSTEM_API_PREFIX}/lark/auth/status", _handle_lark_auth_status)

    app.router.add_get(f"{SYSTEM_API_PREFIX}/event-types", _handle_list_event_types)
    app.router.add_post(f"{SYSTEM_API_PREFIX}/event-types", _handle_create_event_type)
    app.router.add_put(
        f"{SYSTEM_API_PREFIX}/event-types/{{type_id}}", _handle_update_event_type
    )
    app.router.add_delete(
        f"{SYSTEM_API_PREFIX}/event-types/{{type_id}}", _handle_delete_event_type
    )
    # 内置事件唤醒模板（全局 overlay 层；实例层在 app_config_routes）
    app.router.add_get(f"{SYSTEM_API_PREFIX}/event-templates", _handle_event_templates_list)
    app.router.add_put(
        f"{SYSTEM_API_PREFIX}/event-templates/{{type_id}}", _handle_event_template_put
    )

    # 汇总多实例 token 走势 —— 跟单实例 /budget/series 同输出结构
    # 实现: 遍历 apps/*/data/state.db 各跑 budget_log 聚合 SQL, 内存按 at_iso 累加
    app.router.add_get(f"{SYSTEM_API_PREFIX}/budget/series", _handle_system_budget_series)

    # 静态资源：实例 avatar / 动图（仅 GET，相对 apps/{iid}/assets/）
    app.router.add_get(
        r"/employee/{iid:[0-9a-f-]+}/assets/{filename:.*}", _handle_instance_asset
    )

    # 前端构建产物：/assets/* → dist/assets/*
    dist_dir = (
        get_project_root() / "interfaces" / "web" / "employee-console" / "dist"
    )
    if dist_dir.is_dir():
        # assets 子目录（ hashed bundle + css + js + 图片）
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.router.add_static("/assets/", path=str(assets_dir), name="spa-assets")
        # 顶层 favicon.ico / 其它根级静态资源
        for fname in ("favicon.ico", "robots.txt"):
            f = dist_dir / fname
            if f.is_file():
                app.router.add_get(f"/{fname}", _make_static_handler(f))

    # SPA fallback：所有 /system, /instance, /system/*, /instance/*
    # 都服务前端 index.html（路由交给 vue-router 处理；未被精确匹配兜底到这里）
    app.router.add_get("/system", _handle_spa)
    app.router.add_get("/system/{tail:.*}", _handle_spa)
    app.router.add_get("/instance", _handle_spa_root_redirect)
    app.router.add_get("/instance/{tail:.*}", _handle_spa)
    # 简短 alias：/ → /system
    app.router.add_get("/", _handle_root_redirect)

    logger.info("System routes registered under %s", SYSTEM_API_PREFIX)


# ────────────────────────────────────────────────────────────────────────────
# Overview —— 全部实例状态聚合
# ────────────────────────────────────────────────────────────────────────────


async def _handle_system_budget_series(request: web.Request) -> web.Response:
    """GET /api/system/budget/series?hours=24&bucket=hour|day

    汇总多实例的 token 用量走势 —— 跟单实例的 GET /api/employee/{iid}/budget/series
    输出结构相同(`buckets / day_total_used / hour_used / hours / bucket`), 便于前端
    OverviewView 直接复用 OverviewTab 的图表渲染逻辑。

    实现: 遍历 apps/*/data/state.db, 每个 db 跑跟 token_tracker.usage_series 同款
    的 SQL, 内存按 at_iso key 累加各字段(formula: 每个 bucket 的 input/output/total/
    total_summary 等字段累加, count_429 累加)。

    day_total_used / hour_used 从聚合后的 buckets 二次求和得来。
    """
    try:
        q = request.query or {}
        try:
            hours = int(q.get("hours", "24"))
        except ValueError:
            hours = 24
        bucket = (q.get("bucket") or "hour").strip()
        bucket_fmt = {
            "hour": "%Y-%m-%dT%H:00",
            "day": "%Y-%m-%d",
            "minute": "%Y-%m-%dT%H:%M",
        }.get(bucket, "%Y-%m-%dT%H:00")
        import sqlite3
        import time
        from infrastructure.config import get_project_root
        since = time.time() - hours * 3600

        # 遍历每个实例的 state.db, 累加 budget_log
        # 用 dict 合并 at_iso → 各字段求和
        merged: dict[str, dict[str, int]] = {}
        apps_root = get_project_root() / "apps"
        if apps_root.exists():
            for entry in sorted(apps_root.iterdir()):
                if not entry.is_dir():
                    continue
                cfg_path = entry / "config" / "app.yaml"
                if not cfg_path.exists():
                    continue  # 不是有效实例(可能是 eval-sandbox 等)
                db_path = entry / "data" / "state.db"
                if not db_path.exists():
                    continue
                try:
                    conn = sqlite3.connect(str(db_path), timeout=2.0)
                    conn.row_factory = sqlite3.Row
                    try:
                        rows = conn.execute(
                            """
                            SELECT
                                strftime(?, occurred_at, 'unixepoch', '+8 hours') AS b,
                                kind,
                                COALESCE(SUM(input_tokens), 0)  AS s_in,
                                COALESCE(SUM(output_tokens), 0) AS s_out,
                                COALESCE(SUM(total_tokens), 0)  AS s_tot,
                                COUNT(*) AS cnt
                            FROM budget_log
                            WHERE occurred_at >= ?
                            GROUP BY b, kind
                            """,
                            (bucket_fmt, since),
                        ).fetchall()
                    finally:
                        conn.close()
                except Exception:
                    continue  # 该 db 不存在 budget_log 表或损坏 → 跳过
                # 合并到全局
                for r in rows:
                    b = r["b"]
                    bk = merged.setdefault(b, {
                        "at_iso": b, "input": 0, "output": 0, "total": 0,
                        "input_summary": 0, "output_summary": 0, "total_summary": 0,
                        "count_429": 0,
                    })
                    kind = r["kind"] or "llm_call"
                    if kind == "llm_call_429":
                        bk["count_429"] += int(r["cnt"])
                    elif kind == "session_summary":
                        bk["input_summary"] += int(r["s_in"])
                        bk["output_summary"] += int(r["s_out"])
                        bk["total_summary"] += int(r["s_tot"])
                    else:
                        bk["input"] += int(r["s_in"])
                        bk["output"] += int(r["s_out"])
                        bk["total"] += int(r["s_tot"])

        buckets_list = list(merged.values())
        # buckets 在 hour / minute 模式下应按时间正序输出(跟单实例一致的渲染)
        # day 也正序(echarts xAxis category 即可显示)
        buckets_list.sort(key=lambda x: x["at_iso"])
        # 求 day_total_used / hour_used (跨实例聚合后的今日/本时总数)
        import time as _t
        from datetime import datetime, timezone, timedelta
        BJ = timezone(timedelta(hours=8))
        now_bj = datetime.now(BJ)
        today_prefix = now_bj.strftime("%Y-%m-%d")
        hour_prefix = now_bj.strftime("%Y-%m-%dT%H:")
        day_total = 0
        hour_total = 0
        for b in buckets_list:
            at = b["at_iso"]
            if at.startswith(today_prefix):
                day_total += (b["total"] + b["total_summary"])
            if at.startswith(hour_prefix):
                hour_total += (b["total"] + b["total_summary"])

        return web.json_response({
            "buckets": buckets_list,
            "day_total_used": day_total,
            "hour_used": hour_total,
            "hours": hours,
            "bucket": bucket,
        })
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


def _services_summary_safe() -> dict:
    """服务型 agent 摘要（def/服务实例/运行统计）。失败降级为空结构。"""
    try:
        from domain.service.overview import collect_services_overview

        return collect_services_overview()
    except Exception:
        logger.exception("services summary failed")
        return {"defs": [], "def_count": 0, "services": [], "service_count": 0,
                "open_events_total": 0, "last_activity": None}


async def _handle_overview(request: web.Request) -> web.Response:
    """Return aggregated status across all instances.

    轻量实现：扫 registry + 逐个实例 state.db 取运行态 + 全局项目计数。
    未来可扩展为 master 从子进程收集上报。
    """
    try:
        instances = _instances_summary()
        projects = _list_projects_summary()
        services = _services_summary_safe()
        return web.json_response(
            {
                "instances": instances,
                "instance_count": len(instances),
                "active_count": sum(1 for i in instances if i["active"]),
                "projects": projects,
                "project_count": len(projects),
                "services": services,
            }
        )
    except Exception as exc:
        logger.exception("overview failed")
        return web.json_response({"error": str(exc)}, status=500)


def _instances_summary() -> list[dict[str, Any]]:
    """聚合每个实例的 display_name/meta + active + 运行状态。

    三维度独立返回（runtime / process / health）+ 一个 visual 复合字段供前端
    直接识别用。

    runtime / process / health 互不影响 —— lifecycle 核心 RUNNING/BLOCKED 状态
    不会被任何一项改变（reset 也只动 health/wake 审计，不动 affairs.status）。
    """
    registry = _load_registry() or {}
    out: list[dict[str, Any]] = []
    for iid, meta in registry.items():
        active = is_instance_active(iid)
        runtime_state, process_state, health_state, health_reason = (
            _read_instance_runtime_state(iid, active)
        )
        visual_state = _visual_state(runtime_state, process_state, health_state)
        out.append(
            {
                "id": iid,
                "display_name": meta.get("display_name") or iid[:8],
                "active": active,
                "avatar": meta.get("avatar", ""),
                "accent_color": meta.get("accent_color", ""),
                "tagline": meta.get("tagline", ""),
                # 三维度独立返回，前端可各自读
                "runtime_state": runtime_state,   # lifecycle 状态（resting/working/idle）
                "process_state": process_state,    # 物理进程（offline/online）
                "health_state": health_state,      # 健康度（ok/error）—— 事件驱动
                "health_reason": health_reason,    # 失败原因 / 恢复提示
                # 通道状态：每个通道是否已连接（凭证齐全=connected，否则=unconfigured）
                "channels": _read_channel_status(iid),
                # 复合视觉态（前端 status 灯直接用这个）
                "status": visual_state,
            }
        )
    return out


def _parse_iso_to_epoch(iso: str) -> float:
    """ISO 时间字符串 → unix epoch（用于跨表时间戳对比）。

    flow_event_log_events.timestamp 存的是 TEXT（ISO，如 '2026-06-27T14:57:01.877659+00:00'），
    turn.timestamp 存的是 REAL（epoch）。health_state 的 auto-recover 判定需要把两者统一到 epoch
    比"最近成功 assistant turn 是否比 critical event 更新"。

    parse 失败（空串/非法/无法识别时区）→ 返回 -inf（负无穷），使 health 判定的
    `latest_successful_assistant_at >= critical_at` 保守走 "未恢复" 分支——
    即"无法确定 critical 时间时认为它最近、未恢复"，宁可多显示一次 error 也不误报为 ok。
    """
    if not iso:
        return float("-inf")
    try:
        from datetime import datetime, timezone

        # 兼容带 Z / 带偏移 / naive 三种 ISO 写法
        text = iso.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return float("-inf")


def _read_instance_runtime_state(iid: str, active: bool) -> tuple[str, str, str, str]:
    """读实例运行态 → (runtime_state, process_state, health_state, health_reason)。

    **三维度独立观察**，互不干扰，避免动 lifecycle 核心 RUNNING/BLOCKED 状态机：

    ── 1. runtime_state (核心 lifecycle，只读不写) ──
      "working"  affair=RUNNING + 当前有 active wake
      "resting"  affair=BLOCKED/PENDING（数字生命主动等）
      "idle"     affair=RUNNING 无 active wake

    ── 2. process_state (物理进程是否在跑) ──
      "online"   active=True
      "offline"  active=False

    ── 3. health_state (执行健康度，事件驱动 / 不进 lifecycle) ──
      "ok"       最近一次模型调用成功 / 无严重事件
      "error"    最近一次模型调用失败 OR 有未恢复的 critical 事件

    health_state 完全基于两个事件源（不再用 db 间接信号 + 不需 cooldown file）：
      a) runtime_log.db.turn.error:   单次 LLM 调用 / 工具调用的失败
      b) state.db.flow_event_log_events.severity IN ('error','critical'): 事件流级别

    recovery 路径（自动）：
      - 任意一次 role=assistant 的 turn 无 error → ok（"模型成功" = 恢复）
      - 任意一次 severity=info 事件后 → 旧 error/critical 不再触发（按"最近一次"规则）

    前端根据这三维度组合出视觉状态（offline/error/resting/working/idle）。
    """
    # 1. process_state
    if not active:
        return "resting", "offline", "ok", ""

    runtime_db = get_project_root() / "apps" / iid / "data" / "runtime_log.db"
    state_db = get_project_root() / "apps" / iid / "data" / "state.db"

    affair_status: str = ""
    has_active_wake: bool = False
    health_state: str = "ok"
    health_reason: str = ""

    # 2. 读 state.db: affair
    if state_db.exists():
        try:
            import sqlite3

            conn = sqlite3.connect(str(state_db))
            try:
                try:
                    a_row = conn.execute(
                        "SELECT status FROM affairs ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
                    if a_row:
                        affair_status = str(a_row[0] or "").upper()
                except sqlite3.OperationalError:
                    pass
            finally:
                conn.close()
        except Exception:
            pass

    # 3. 读 runtime_log.db: turns (active wake + 最近的成败) + flow events
    # 把"最近一次 turn" 和 "最近一次 error turn 的时间戳" 都取出来
    latest_turn_id: int = 0
    latest_turn_role: str = ""
    latest_turn_has_error: bool = False
    latest_turn_error_text: str = ""
    # 最近一次成功 assistant turn 的 epoch（用于 auto-recover 判定）。
    latest_successful_assistant_at: float = 0.0
    latest_critical_event_at_iso: str = ""
    latest_critical_event_summary: str = ""

    if runtime_db.exists():
        try:
            import sqlite3

            conn = sqlite3.connect(str(runtime_db))
            try:
                # 最近一次 turn（不论 role）
                try:
                    latest = conn.execute(
                        "SELECT id, role, COALESCE(error, ''), started_at IS NOT NULL "
                        "FROM turn ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    # ↑ sqlite 不识别列名（started_at 不在 turn），换简单版
                except sqlite3.OperationalError:
                    latest = None
                # 上面语句会因列名错失败，使用下面这个稳的
                try:
                    latest = conn.execute(
                        "SELECT id, role, COALESCE(error, '') FROM turn ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if latest:
                        latest_turn_id = int(latest[0] or 0)
                        latest_turn_role = str(latest[1] or "")
                        latest_turn_error_text = str(latest[2] or "")
                        latest_turn_has_error = bool(latest_turn_error_text)
                except sqlite3.OperationalError:
                    pass

                # auto-recover 用的"最近一次成功 assistant turn"时间戳（REAL epoch）。
                # 只有 role=assistant 且无 error 的 turn 才算"模型成功"——user turn 成功
                # 不代表模型能工作。无成功 turn（实例从没跑过）→ 0.0，让恢复判定保守放行。
                # 见 health_state 判定段（"recovered"）。
                try:
                    succ_row = conn.execute(
                        "SELECT timestamp FROM turn "
                        "WHERE role='assistant' AND (error IS NULL OR error='') "
                        "ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if succ_row:
                        latest_successful_assistant_at = float(succ_row[0] or 0.0)
                except sqlite3.OperationalError:
                    pass

                # active wake：只看「最新一条 wake」的 ended_at。
                # 旧的失败 wake 可能因进程重启/异常留下 ended_at IS NULL 的孤儿，
                # 如果用 "任意一条 NULL" 判定 working，孤儿会永久把状态灯钉死。
                # 真正在跑的 wake 一定是 id 最大的那一条且尚未 end。
                try:
                    latest_wake_row = conn.execute(
                        "SELECT COALESCE(ended_at, 0) FROM wake "
                        "ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if latest_wake_row and float(latest_wake_row[0] or 0) == 0:
                        has_active_wake = True
                except sqlite3.OperationalError:
                    pass
            finally:
                conn.close()
        except Exception:
            pass

    # 3b. 读 state.db.flow_event_log_events: 最近 critical/error
    if state_db.exists():
        try:
            import sqlite3

            conn = sqlite3.connect(str(state_db))
            try:
                try:
                    evt = conn.execute(
                        "SELECT timestamp, summary FROM flow_event_log_events "
                        "WHERE severity IN ('error','critical') "
                        "ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if evt:
                        latest_critical_event_at_iso = str(evt[0] or "")
                        latest_critical_event_summary = str(evt[1] or "")
                except sqlite3.OperationalError:
                    pass
            finally:
                conn.close()
        except Exception:
            pass

    # 4. runtime_state（lifecycle 只读）
    if affair_status in ("BLOCKED", "PENDING"):
        runtime_state = "resting"
    elif has_active_wake:
        runtime_state = "working"
    else:
        runtime_state = "idle"

    # 5. health_state（事件驱动）
    # 优先级：未恢复的 critical 事件 > 最近 turn error > 默认 ok
    #
    # BUG 修复（2026-06-29）：原实现只看"DB 里是否有 severity=error 的 flow_event"就 error，
    # 导致实例一旦撞过 3 次失败写了 critical event，即便后来已恢复正常产出 assistant turn，
    # health 也永久 stuck 在 error（前端红灯钉死）。alpha/贝塔实测确认：今天 10:36/10:54
    # 已恢复成功 turn，但 health 仍 error。
    #
    # 正确语义（与模块 docstring :218-219 一致）：任意一次成功的 assistant turn
    # （比 critical event 更新）= 模型已恢复。用 epoch 对比跨表异构时间戳
    # （turn.timestamp=REAL, flow_event timestamp=TEXT ISO）。
    critical_at = _parse_iso_to_epoch(latest_critical_event_at_iso or "")
    # recovered = 最近成功 assistant turn 比 critical event 更新（含相等，保守起见视为已覆盖）
    # 仅当确实有过成功 assistant turn（>0）才算恢复——从没成功过的实例不能靠这个翻成 ok。
    recovered = (
        latest_successful_assistant_at > 0
        and latest_successful_assistant_at >= critical_at
    )
    if latest_critical_event_at_iso and not recovered:
        # 有未恢复的 critical 事件（最近成功 turn 早于故障）→ error
        health_state = "error"
        health_reason = (
            f"事件流严重错误：{latest_critical_event_summary or 'unknown'}"
            f"（{latest_critical_event_at_iso}）"
        )
    elif latest_critical_event_at_iso and recovered:
        # 故障已被后续成功 turn 覆盖 → 恢复成 ok，reason 留一个提示便于前端展示"已恢复"
        health_state = "ok"
        health_reason = (
            f"已恢复：最近成功 assistant turn（epoch={latest_successful_assistant_at:.0f}）"
            f"覆盖了历史故障（{latest_critical_event_at_iso}）"
        )
    elif latest_turn_has_error:
        health_state = "error"
        health_reason = (
            f"模型调用失败：{latest_turn_error_text[:200]}（turn #{latest_turn_id}, role={latest_turn_role}）"
        )
    else:
        health_state = "ok"
        if latest_turn_id:
            health_reason = f"无错误，最近成功 turn #{latest_turn_id}（role={latest_turn_role or '—'}）"
        else:
            health_reason = ""

    return runtime_state, "online", health_state, health_reason


def _visual_state(runtime: str, process: str, health: str) -> str:
    """Three-axis state → single visual status for frontend.

    优先级：process=offline → 离线；health=error → 异常；
    其它 → 跟 runtime 一致（resting/working/idle）。
    runtime 字段（RUNNING/BLOCKED）原样保留，模型逻辑完全不受影响。
    """
    if process == "offline":
        return "offline"
    if health == "error":
        return "error"
    return runtime


def _read_channel_status(iid: str) -> list[dict[str, str]]:
    """读实例各通道的连接状态——有凭证=connected，无凭证=unconfigured。"""
    import yaml as _yaml
    import os as _os

    root = get_project_root()
    cfg_path = root / "apps" / iid / "config" / "app.yaml"
    secrets_path = root / "apps" / iid / "config" / "secrets.env"
    if not cfg_path.exists():
        return []
    try:
        cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []

    # 读 secrets.env
    secrets: dict[str, str] = {}
    if secrets_path.exists():
        for line in secrets_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                secrets[k.strip()] = v.strip().strip('"').strip("'")

    # 通道字段统一收敛到 channels.<type>
    channels = []

    # 飞书：channels.feishu.app_id
    ch_feishu = (cfg.get("channels") or {}).get("feishu") or {}
    feishu_app_id = str(ch_feishu.get("app_id") or "").strip()
    feishu_secret = secrets.get("FEISHU_APP_SECRET", "").strip()
    # 还是 init_instance 模板的占位值 = 用户没填，不算配好（判法和起适配器那边同源）
    from infrastructure.bootstrap.instance import is_template_placeholder
    _feishu_set = bool(feishu_app_id and feishu_secret) and not (
        is_template_placeholder(feishu_app_id) or is_template_placeholder(feishu_secret))
    channels.append({
        "platform": "feishu",
        "label": "飞书",
        "status": "connected" if _feishu_set else "unconfigured",
        "identity": feishu_app_id[:16] + "…" if len(feishu_app_id) > 16 else feishu_app_id,
    })

    # 微信：WECHAT_BOT_TOKEN
    wechat_token = secrets.get("WECHAT_BOT_TOKEN", "").strip()
    ch_wechat = (cfg.get("channels") or {}).get("wechat") or {}
    wechat_bot_id = str(ch_wechat.get("bot_id") or "").strip()
    channels.append({
        "platform": "wechat",
        "label": "微信",
        "status": "connected" if wechat_token else "unconfigured",
        "identity": wechat_bot_id[:16] + "…" if len(wechat_bot_id) > 16 else wechat_bot_id,
    })

    return channels


# ────────────────────────────────────────────────────────────────────────────
# Instances —— 卡片元数据 Pillar
# ────────────────────────────────────────────────────────────────────────────


async def _handle_instances(request: web.Request) -> web.Response:
    """GET /api/system/instances —— 卡片完整字段（含 avatar/color/tagline/status）。"""
    return web.json_response({"instances": _instances_summary()})


async def _handle_update_instance(request: web.Request) -> web.Response:
    """PATCH /api/system/instances/{iid} —— 改卡片元数据，写入 app.yaml。

    支持字段（按白名单过滤，防止越权写其他字段）：
      avatar / accent_color / tagline / display_name
    """
    iid = request.match_info["iid"]
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON body"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)

    allowed = ("display_name", "avatar", "accent_color", "tagline")
    updates: dict[str, Any] = {}
    for key in allowed:
        if key in body:
            value = body[key]
            if value is None:
                value = ""
            text = str(value).strip()
            if key == "display_name" and not text:
                return web.json_response(
                    {"error": "display_name must not be empty"}, status=400
                )
            updates[key] = text

    if not updates:
        return web.json_response(
            {"error": "no updatable fields supplied (allowed: avatar, accent_color, tagline, display_name)"},
            status=400,
        )

    try:
        _patch_instance_app_yaml(iid, updates)
    except Exception as exc:
        logger.exception("instance update failed")
        return web.json_response({"error": str(exc)}, status=500)

    # 读回最新 registry
    registry = _load_registry()
    meta = registry.get(iid, {})
    return web.json_response(
        {
            "ok": True,
            "instance": {
                "id": iid,
                "display_name": meta.get("display_name") or iid[:8],
                "avatar": meta.get("avatar", ""),
                "accent_color": meta.get("accent_color", ""),
                "tagline": meta.get("tagline", ""),
            },
        }
    )


_wechat_login_state: dict[str, Any] = {}


async def _handle_wechat_qrcode(request: web.Request) -> web.Response:
    """POST /api/system/instances/{iid}/wechat-login/qrcode —— 获取二维码。

    ClawBot API 格式（来自 npm 包 @tencent-weixin/openclaw-weixin 2.4.4 源码）：
      POST /ilink/bot/get_bot_qrcode?bot_type=3  body={"local_token_list":[]}
      返回 {qrcode: "token", qrcode_img_content: "https://...", ret: 0}
    """
    iid = request.match_info["iid"]
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)

    import httpx

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                "https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3",
                json={"local_token_list": []},
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        logger.exception("wechat qrcode fetch failed")
        return web.json_response({"error": f"获取二维码失败: {exc}"}, status=502)

    if data.get("ret") not in (0, None):
        return web.json_response(
            {"error": f"ClawBot 返回错误: {data.get('err_msg', data.get('ret'))}"}, status=502
        )

    qrcode_token = data.get("qrcode") or ""
    qrcode_url = data.get("qrcode_img_content") or ""

    if not qrcode_token or not qrcode_url:
        return web.json_response(
            {"error": f"ClawBot 未返回二维码数据, response: {data}"}, status=502
        )

    _wechat_login_state[iid] = {"qrcode_token": qrcode_token, "status": "pending"}

    return web.json_response({"qrcode_url": qrcode_url, "qrcode_token": qrcode_token})


async def _handle_wechat_login_status(request: web.Request) -> web.Response:
    """GET /api/system/instances/{iid}/wechat-login/status —— 轮询扫码状态。

    ClawBot API 格式：
      GET /ilink/bot/get_qrcode_status?qrcode=xxx  (长轮询 hold 35s)
      返回 status: wait | scaned | need_verifycode | confirmed | expired

    confirmed 时返回 ilink_bot_id + bot_token。
    """
    iid = request.match_info["iid"]
    state = _wechat_login_state.get(iid)
    if not state:
        return web.json_response({"status": "pending"})

    if state.get("status") == "confirmed":
        return web.json_response({
            "status": "confirmed",
            "bot_id": state.get("bot_id", ""),
            "token_written": state.get("token_written", False),
        })

    qrcode_token = state.get("qrcode_token", "")
    if not qrcode_token:
        return web.json_response({"status": "pending"})

    import httpx

    try:
        async with httpx.AsyncClient(timeout=40) as client:
            resp = await client.get(
                f"https://ilinkai.weixin.qq.com/ilink/bot/get_qrcode_status?qrcode={qrcode_token}",
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        return web.json_response({"status": "pending"})

    status = data.get("status", "")
    # 映射状态给前端理解
    if status == "confirmed":
        bot_token = data.get("bot_token") or ""
        bot_id = data.get("ilink_bot_id") or data.get("bot_id") or ""
        if bot_token:
            _write_env_secret(iid, "WECHAT_BOT_TOKEN", bot_token)
            try:
                _patch_instance_app_yaml(iid, {
                    "channels": {
                        "wechat": {
                            "type": "wechat_clawbot",
                            "domain": "https://ilinkai.weixin.qq.com",
                            "bot_id": bot_id,
                        }
                    }
                })
            except Exception:
                pass
            _wechat_login_state[iid] = {"status": "confirmed", "bot_id": bot_id, "token_written": True}
            return web.json_response({
                "status": "confirmed",
                "bot_id": bot_id,
                "token_written": True,
            })
    elif status == "scaned":
        return web.json_response({"status": "scaned", "message": "已扫码，等待确认…"})
    elif status == "need_verifycode":
        return web.json_response({"status": "need_verifycode", "message": "请在手机上输入验证码"})
    elif status == "expired":
        return web.json_response({"status": "expired", "message": "二维码已过期，请重新获取"})

    return web.json_response({"status": "wait"})


async def _handle_wechat_qr_page(request: web.Request) -> web.Response:
    """GET /api/system/instances/{iid}/wechat-login/qr-page?qrcode_url=xxx

    后端用 Python qrcode 库把 ClawBot 返回的 URL 编码成 PNG 图片。
    微信原始页面是 JS 渲染的 + X-Frame-Options: DENY——不能直接 iframe。
    """
    qr_url = request.query.get("qrcode_url") or ""
    if not qr_url:
        return web.Response(text="missing qrcode_url", status=400)

    import io
    import qrcode

    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)

    return web.Response(body=buf.getvalue(), content_type="image/png")


def _write_env_secret(iid: str, key: str, value: str) -> None:
    """往实例 secrets.env 写入/更新一个 key。"""
    secrets_path = get_project_root() / "apps" / iid / "config" / "secrets.env"
    secrets_path.parent.mkdir(parents=True, exist_ok=True)
    lines = secrets_path.read_text(encoding="utf-8").splitlines() if secrets_path.exists() else []
    written = False
    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith(f"{key}="):
            out.append(f"{key}={value}")
            written = True
        else:
            out.append(raw)
    if not written:
        out.append(f"{key}={value}")
    secrets_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")


def _patch_instance_app_yaml(iid: str, updates: dict[str, Any]) -> None:
    """把 updates 合并写入 apps/{iid}/config/app.yaml（整体重写）。"""
    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(iid)
    if not path.exists():
        raise FileNotFoundError(f"instance config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"instance config is not a mapping: {path}")
    for key, value in updates.items():
        raw[key] = value
    path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


# ────────────────────────────────────────────────────────────────────────────
# Projects —— 跨实例共享
# ────────────────────────────────────────────────────────────────────────────


async def _handle_projects(request: web.Request) -> web.Response:
    """GET /api/system/projects[?iid=xxx] —— 全部项目或某实例参与的项目。

    按 iid 过滤：复用 ProjectConfig.get_position_for_instance（positions.assignees
    含该 iid 才返回该 project）。
    """
    iid = (request.query.get("iid") or "").strip()
    try:
        from domain.project.loader import load_all_projects

        all_projects = load_all_projects() or {}
    except Exception as exc:
        logger.exception("projects load failed")
        return web.json_response({"error": str(exc)}, status=500)

    items: list[dict[str, Any]] = []
    for pid, cfg in all_projects.items():
        if iid:
            position = cfg.get_position_for_instance(iid)
            if position is None and cfg.manager != iid:
                continue  # 该实例不参与此项目，过滤掉
        items.append(_project_summary(pid, cfg, iid))

    return web.json_response({"projects": items, "project_count": len(items)})


def _instance_display_names(iids: list[str]) -> dict[str, str]:
    """Convert instance UUID list to {iid: display_name} lookup."""
    if not iids:
        return {}
    registry = _load_registry() or {}
    out = {}
    for iid in iids:
        if not iid:
            continue
        if iid in registry:
            out[iid] = registry[iid].get("display_name") or iid[:8]
        elif isinstance(iid, str) and not (iid.startswith("c-") or len(iid) >= 16):
            # 不是 UUID 形态（比如 'human:张三'）—— 原样作为 display name
            out[iid] = iid
        else:
            out[iid] = (iid or "").strip()[:8] + "…" if iid else "—"
    return out


def _project_summary(pid: str, cfg: Any, viewer_iid: str = "") -> dict[str, Any]:
    position_for_viewer = (
        cfg.get_position_for_instance(viewer_iid) if viewer_iid else None
    )
    manager_iid = str(getattr(cfg, "manager", "")).strip()
    # 收集所有 position 里的 assignee，做批量 name lookup（避免每个 position 都查一次）
    positions_raw = []
    all_iids = [manager_iid] if manager_iid else []
    for p in (getattr(cfg, "positions", []) or []):
        for a in (p.assignees or []):
            if str(a).strip() not in all_iids:
                all_iids.append(str(a).strip())
    name_lookup = _instance_display_names(all_iids)

    positions = []
    for p in (getattr(cfg, "positions", []) or []):
        assignees = [str(a).strip() for a in (p.assignees or []) if str(a).strip()]
        positions.append({
            "id": p.id,
            "name": p.name,
            "assignees": assignees,
            "assignee_names": [name_lookup.get(a, a[:8] + "…" if a else "—") for a in assignees],
        })

    return {
        "id": pid,
        "name": getattr(cfg, "name", pid),
        "description": getattr(cfg, "description", ""),
        "status": getattr(cfg, "status", "active"),
        "manager": manager_iid,
        "manager_name": name_lookup.get(manager_iid, manager_iid[:8] + "…" if manager_iid else "—"),
        "group_chat_id": getattr(cfg, "group_chat_id", ""),
        "positions": positions,
        "viewer_position": position_for_viewer.name if position_for_viewer else None,
    }


def _list_projects_summary() -> list[dict[str, Any]]:
    from domain.project.loader import load_all_projects

    all_projects = load_all_projects() or {}
    return [_project_summary(pid, cfg) for pid, cfg in all_projects.items()]


async def _handle_create_project(request: web.Request) -> web.Response:
    """POST /api/system/projects —— 新建项目。

    Body: {name, description?, manager, positions?:[{id,name,assignees[]}], group_chat_id?}
    使用 domain.project.manager.create_project_full 创建骨架（不 emit 事件；
    事件触发由前端另行决定或后续按需补；保持 system API 作为纯 CRUD）。
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)

    name = str(body.get("name") or "").strip()
    if not name:
        return web.json_response({"error": "name is required"}, status=400)
    description = str(body.get("description") or "")
    manager = str(body.get("manager") or "").strip()
    group_chat_id = str(body.get("group_chat_id") or "").strip()
    raw_positions = body.get("positions") or []
    if not isinstance(raw_positions, list):
        raw_positions = []
    positions = [
        {
            "id": str(p.get("id") or p.get("name") or "").strip(),
            "name": str(p.get("name") or p.get("id") or "").strip(),
            "assignees": [
                str(a).strip() for a in (p.get("assignees") or []) if str(a).strip()
            ],
        }
        for p in raw_positions
        if isinstance(p, dict)
    ]
    # 必须有至少一个 position 给到 manager，否则 manager 拿不到角色
    if not any(manager in p["assignees"] for p in positions) and manager:
        positions.insert(
            0,
            {
                "id": "lead",
                "name": "Lead",
                "assignees": [manager],
            },
        )

    # project_id 用 name slug + 短随机后缀（避免冲突）
    import re
    import secrets

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.lower()).strip("-") or "project"
    project_id = f"{slug}-{secrets.token_hex(3)}"

    try:
        from domain.project.manager import create_project_full

        ok = create_project_full(
            project_id, name, description, manager, positions, group_chat_id
        )
        if not ok:
            return web.json_response(
                {"error": "create_project_full returned False"}, status=500
            )
    except Exception as exc:
        logger.exception("project create failed")
        return web.json_response({"error": str(exc)}, status=500)

    # 读回完整结构返回
    from domain.project.loader import load_project

    cfg = load_project(project_id)
    return web.json_response(
        {"ok": True, "project": _project_summary(project_id, cfg) if cfg else {"id": project_id, "name": name}}
    )


async def _handle_create_instance(request: web.Request) -> web.Response:
    """POST /api/system/instances —— 新建实例（init_instance + 自动初始化）。

    Body: {display_name, tagline?, accent_color?, avatar?, feishu_app_id?, feishu_app_secret?, glm_api_key?}
    Returns: {ok, instance: {...}} + 提示重启网关后实例才自动 spawn。
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)
    display_name = str(body.get("display_name") or "").strip()
    if not display_name:
        return web.json_response({"error": "display_name is required"}, status=400)

    try:
        from infrastructure.bootstrap.instance import init_instance
    except Exception as exc:
        logger.exception("init_instance import failed")
        return web.json_response(
            {"error": f"cannot import init_instance: {exc}"}, status=500
        )

    glm_api_key = str(body.get("glm_api_key") or "").strip()
    feishu_app_id = str(body.get("feishu_app_id") or "").strip()
    feishu_app_secret = str(body.get("feishu_app_secret") or "").strip()

    # 出厂配套判定（2026-11-09 zhp：协作概念开箱即用）：创建前没有任何实例
    # = 首次建（开箱第一建）→ 创建后自动配套执行马仔+内部群。仅此一次。
    from infrastructure.config import _load_registry
    _was_first = not (_load_registry() or {})

    try:
        inst_path = init_instance(
            display_name,
            glm_api_key=glm_api_key,
            feishu_app_id=feishu_app_id,
            feishu_app_secret=feishu_app_secret,
        )
    except SystemExit as exc:
        return web.json_response({"error": f"init_instance aborted: {exc}"}, status=400)
    except Exception as exc:
        logger.exception("init_instance failed")
        return web.json_response({"error": str(exc)}, status=500)

    iid = inst_path.name
    # user 想给新实例带上的元数据（tagline/accent_color/avatar）写到 app.yaml
    extra_updates: dict[str, Any] = {}
    if body.get("tagline"):
        extra_updates["tagline"] = str(body["tagline"]).strip()
    if body.get("accent_color"):
        extra_updates["accent_color"] = str(body["accent_color"]).strip()
    if body.get("avatar"):
        extra_updates["avatar"] = str(body["avatar"]).strip()
    # born_at 不在此写（2026-11-06 归属修正）：创建标记唯一归属 init_instance
    # 的 _gen_config——CLI/HTTP/向导三个创建入口全覆盖，此处补写会双写。
    try:
        _patch_instance_app_yaml(iid, extra_updates)
    except Exception:
        # 非关键：registry 已经能扫到 display_name，元数据失败不阻塞创建
        logger.warning("could not apply extra updates to %s", iid, exc_info=True)

    # 读回 registry 给完整 instance 字段
    registry = _load_registry() or {}
    meta = registry.get(iid, {})

    # 自动加入 last_active.json + 直接 spawn 子进程（不需要重启 gateway）
    spawn_ok = False
    spawn_error = ""
    try:
        from gateway.instance_supervisor import write_last_active, InstanceSupervisor
        # 把新实例追加到 last_active.json
        import json as _json
        path = get_project_root() / "var" / "run" / "last_active.json"
        existing = []
        if path.exists():
            try:
                existing = list(_json.loads(path.read_text(encoding="utf-8")).get("instances") or [])
            except Exception:
                existing = []
        if iid not in existing:
            existing.append(iid)
        write_last_active(existing)

        # 直接 spawn（如果 supervisor 存在的话）
        sup = request.app.get("supervisor")
        if sup and isinstance(sup, InstanceSupervisor):
            import asyncio as _aio
            await sup._spawn(iid)
            spawn_ok = True
        else:
            spawn_ok = False
            spawn_error = "supervisor not available in app context"
    except Exception as exc:
        spawn_error = str(exc)
        logger.warning("auto-spawn new instance %s failed: %s", iid, exc)

    # 出厂配套（2026-11-09 zhp 拍板"做"）：开箱第一建 → 自动配套执行马仔
    # + 内部群 + 主人派活提示段。失败不阻塞创建结果（马仔可后补）。
    provisioned = None
    if _was_first:
        try:
            import yaml as _yaml

            from infrastructure.bootstrap.instance import provision_first_minion

            app_yaml = inst_path / "config" / "app.yaml"
            owner_model = {}
            if app_yaml.exists():
                owner_model = (_yaml.safe_load(app_yaml.read_text(encoding="utf-8")) or {}).get("model") or {}
            owner_key = ""
            sec = inst_path / "config" / "secrets.env"
            if sec.exists():
                for _line in sec.read_text(encoding="utf-8").splitlines():
                    if _line.startswith("LLM_API_KEY="):
                        owner_key = _line.split("=", 1)[1].strip()
            provisioned = provision_first_minion(
                iid, display_name, owner_model, owner_key)
        except Exception:
            logger.warning("provision_first_minion failed for %s", iid, exc_info=True)

    result_hint = (
        f"新实例「{display_name}」已初始化"
        + (f"并自动启动（PID 已 spawn）。" if spawn_ok else
           f"。自动 spawn 失败（{spawn_error}），请重启网关 `digital-life restart`。")
        + " 首次唤醒前请确保 secrets.env 的 LLM_API_KEY 与 FEISHU_APP_SECRET 正确。"
    )

    return web.json_response({
        "ok": True,
        "instance": {
            "id": iid,
            "display_name": meta.get("display_name") or display_name,
            "tagline": meta.get("tagline", ""),
            "accent_color": meta.get("accent_color", ""),
            "avatar": meta.get("avatar", ""),
            "active": is_instance_active(iid),
            "spawned": spawn_ok,
            "provisioned_minion": bool(provisioned),
            "hint": result_hint,
        },
    })


async def _handle_project_detail(request: web.Request) -> web.Response:
    """GET /api/system/projects/{pid} —— 项目详情示意 + tasks/workspace 概况 + memory 路径占位。"""
    pid = _safe_relative_name(request.match_info["pid"])
    if not pid:
        return web.json_response({"error": "invalid pid"}, status=400)
    from domain.project.loader import load_project

    cfg = load_project(pid)
    if not cfg:
        return web.json_response({"error": "project not found"}, status=404)

    summary = _project_summary(pid, cfg)
    # 项目本体里能看的额外字段（goal/kpis/thesis/reviews）
    summary["goal"] = getattr(cfg, "goal", "")
    summary["kpis"] = list(getattr(cfg, "kpis", []) or [])
    summary["thesis"] = getattr(cfg, "thesis", "")
    summary["review_schedule"] = getattr(cfg, "review_schedule", "")

    # 项目目录里有的内容
    project_dir = get_project_root() / "projects" / pid
    summary["workspace_dir"] = str(project_dir / "docs") if (project_dir / "docs").exists() else ""
    summary["memory_dir"] = str(project_dir / "memory") if (project_dir / "memory").exists() else ""
    summary["files"] = _scan_project_files(project_dir)

    # tasks 计数 — Phase 4:走 global_todos.db WHERE project_id=pid
    try:
        from domain.project.crud import list_deliverables
        tasks = list_deliverables(db=None, project_id=pid)
        status_counts: dict[str, int] = {}
        for t in tasks:
            s = str(t.get("status") or "open")
            status_counts[s] = status_counts.get(s, 0) + 1
        summary["task_count"] = len(tasks)
        summary["task_status"] = status_counts
    except Exception:
        summary["task_count"] = 0
        summary["task_status"] = {}

    return web.json_response({"project": summary})


def _scan_project_files(project_dir: Path) -> list[dict[str, str]]:
    """列出项目目录里的重要文件（docs/、memory/、data/、根级 *.md 等）。"""
    out: list[dict[str, str]] = []
    if not project_dir.exists():
        return out
    for root, dirs, files in __import__("os").walk(project_dir):
        # 跳过 data 目录的 sqlite/db；保留 docs/memory
        rel = str(Path(root).relative_to(project_dir)).replace("\\", "/")
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__"}]
        for f in files:
            if f.endswith((".db", ".sqlite", ".sqlite3")) and rel == "data":
                continue
            path = (Path(root) / f).relative_to(project_dir)
            out.append({
                "path": str(path).replace("\\", "/"),
                "size_bytes": (Path(root) / f).stat().st_size,
            })
    return out[:60]  # cap


async def _handle_project_tasks(request: web.Request) -> web.Response:
    """GET /api/system/projects/{pid}/tasks —— 项目下所有 deliverables。

    Phase 4 (2026-06-24): list_deliverables 内部走 global_todos.db,
    无项目本地 db。返回 WHERE project_id=pid AND linked_deliverable_id != '' 的 todo。
    """
    pid = _safe_relative_name(request.match_info["pid"])
    if not pid:
        return web.json_response({"error": "invalid pid"}, status=400)
    try:
        from domain.project.crud import list_deliverables
        tasks = list_deliverables(db=None, project_id=pid)
    except Exception as exc:
        logger.exception("list project tasks failed")
        return web.json_response({"tasks": [], "error": str(exc)})
    # 同时给每个 assignee_instance 配 display_name
    name_lookup = _instance_display_names([
        str(t.get("assignee_instance") or "") for t in tasks if t.get("assignee_instance")
    ])
    enriched = []
    for t in tasks:
        aid = str(t.get("assignee_instance") or "")
        t2 = dict(t)
        t2["assignee_name"] = name_lookup.get(aid, aid[:8] + "…" if aid else "—")
        enriched.append(t2)
    return web.json_response({"tasks": enriched, "task_count": len(enriched)})


async def _handle_knock_instance(request: web.Request) -> web.Response:
    """POST /api/system/instances/{iid}/knock —— 跨进程敲门（SIGUSR2）。

    worker 进程（子代理/服务）emit 事件后经此通知实例执行进程"队列有新
    事件，尽快巡"：supervisor 直发 SIGUSR2，实例的巡队列等待拍被打断。
    纯加速通知，有损安全——发不通时事件仍在共享队列，cron tick 兜底。
    """
    iid = request.match_info["iid"]
    sup = request.app.get("supervisor")
    if sup is None:
        return web.json_response(
            {"ok": False, "reason": "supervisor not available in app context"},
            status=503,
        )
    # 信号号走兼容层常量：Windows 没有 SIGUSR2（引用即 AttributeError），
    # 敲门由 supervisor 换 stdin-KNOCK 通道——此前这里直接写 signal.SIGUSR2，
    # Windows 上本接口恒 500
    from infrastructure.platform_compat import KNOCK_SIGNUM

    ok = sup.signal_process(iid, KNOCK_SIGNUM)
    return web.json_response({"ok": bool(ok)})


async def _handle_reset_affair(request: web.Request) -> web.Response:
    """POST /api/system/instances/{iid}/affairs/reset —— 解卡：abort 卡住的 wake。

    **重要原则**：不动 lifecycle 核心 RUNNING/BLOCKED 状态。这条命令只做
    「清除健康态 error 的可能根因」—— 把 audit_DB 里 ended_at IS NULL 的
    长 wake 标 ended，使 health_state 在下次心跳时回落到 ok。

    affair 的 RUNNING/BLOCKED 切换继续由 lifecycle 模型自主决定（emit_wait /
    emit_done）—— 任何模型逻辑都不受这 endpoint 影响。

    Body 可选: {abort_stuck_wakes: bool = true, also_unblock_affair: bool = false}
    """
    iid = request.match_info["iid"]
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    abort_wakes = bool(body.get("abort_stuck_wakes", True))
    also_unblock = bool(body.get("also_unblock_affair", False))

    # 1. abort stuck wakes（默认做，无副作用）
    aborted_wakes = _abort_stuck_wakes(iid) if abort_wakes else 0

    # 1b. 注：health_state 是事件驱动的（基于 turn.error / flow_event severity），
    #     abort 完卡住的 wake 后，下次 poll 自动重判 → ok
    #     不需要手动 cooldown file 标记

    # 2. 也清 BLOCKED affair → RUNNING（默认不做，仅在用户主动确认时）
    affairs_unblocked = 0
    if also_unblock:
        try:
            from infrastructure.config import set_current_instance_id, reset_current_instance_id
            token = set_current_instance_id(iid)
            try:
                from domain.lifecycle.affairs.runtime import (
                    list_affairs, update_affair, clear_wait_intent,
                )
                from domain.lifecycle.state_machine import AffairStatus
                blocked = list_affairs(status=AffairStatus.BLOCKED)
                for aff in blocked:
                    aid = getattr(aff, "affair_id", None) or (aff.get("affair_id") if isinstance(aff, dict) else None)
                    if not aid:
                        continue
                    update_affair(aid, status=AffairStatus.RUNNING.value)
                    try:
                        clear_wait_intent(aid)
                    except Exception:
                        pass
                    affairs_unblocked += 1
            finally:
                reset_current_instance_id(token)
        except Exception as exc:
            logger.exception("also_unblock failed")

    return web.json_response({
        "ok": True,
        "instance_id": iid,
        "wakes_aborted": aborted_wakes,
        "affairs_unblocked": affairs_unblocked,
        "hint": (
            f"abort {aborted_wakes} 个卡住的 wake。"
            + (f" also reset {affairs_unblocked} 个 BLOCKED affair(s) → RUNNING。" if also_unblock else "")
            + " lifecycle 状态机的 RUNNING/BLOCKED 切换仍由模型自主决定。"
        ),
    })


def _abort_stuck_wakes(iid: str) -> int:
    """把 audit 库里 ended_at IS NULL 的旧 wake 全部标 ended（防止再被认成"进行中"）。

    wakes 表位于 ``apps/{iid}/data/runtime_log.db`` 的 ``wake`` 表（单数）。
    """
    try:
        import sqlite3
        import time

        runtime_db = get_project_root() / "apps" / iid / "data" / "runtime_log.db"
        if not runtime_db.exists():
            return 0
        conn = sqlite3.connect(str(runtime_db))
        try:
            cur = conn.cursor()
            try:
                cur.execute("UPDATE wake SET ended_at = ? WHERE ended_at IS NULL", (time.time(),))
                rowcount = cur.rowcount
                conn.commit()
                return rowcount
            except sqlite3.OperationalError:
                return 0
        finally:
            conn.close()
    except Exception:
        logger.warning("abort stuck wakes failed", exc_info=True)
    return 0


async def _handle_abort_wake(request: web.Request) -> web.Response:
    """POST /api/system/instances/{iid}/wakes/{wake_id}/abort —— 强制 abort 单个 wake。

    Body 可选: {reason: str}
    """
    iid = request.match_info["iid"]
    wake_id = request.match_info["wake_id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason") or "aborted by console")

    try:
        import sqlite3
        import time

        runtime_db = get_project_root() / "apps" / iid / "data" / "runtime_log.db"
        if not runtime_db.exists():
            return web.json_response({"error": "runtime_log.db not found"}, status=404)
        conn = sqlite3.connect(str(runtime_db))
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "UPDATE wake SET ended_at = ? WHERE id = ?",
                    (time.time(), wake_id),
                )
                if cur.rowcount == 0:
                    return web.json_response({"error": "wake not found"}, status=404)
                conn.commit()
            except sqlite3.OperationalError as exc:
                return web.json_response({"error": f"db error: {exc}"}, status=500)
        finally:
            conn.close()
    except Exception as exc:
        logger.exception("abort wake failed")
        return web.json_response({"error": str(exc)}, status=500)

    return web.json_response({
        "ok": True,
        "instance_id": iid,
        "wake_id": wake_id,
        "reason": reason,
    })


async def _handle_gateway_restart(request: web.Request) -> web.Response:
    """POST /api/system/gateway/restart —— 重启 gateway 主进程（含所有实例子进程）。

    实现机制：写一个 trigger 文件，master 主循环的 restart watcher 检测到后
    spawn 一个独立 session 的 `digital-life restart` 子进程——与 CLI 重启语义
    完全一致（stop 老 master → start 新 master），**裸跑环境也自重启**，
    不依赖 launchd/systemd 等外部 wrapper。

    Body 可选: {reason: str}
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason") or "manual trigger from console")

    # 写 trigger 文件（master restart watcher 检测到它后 spawn detached restart）
    trigger_path = get_project_root() / "var" / "run" / ".restart_requested"
    try:
        trigger_path.parent.mkdir(parents=True, exist_ok=True)
        import time
        trigger_path.write_text(
            f"reason={reason}\nrequested_at={time.time()}\n",
            encoding="utf-8",
        )
    except Exception as exc:
        logger.exception("write restart trigger failed")
        return web.json_response({"error": str(exc)}, status=500)

    return web.json_response({
        "ok": True,
        "reason": reason,
        "hint": "重启请求已写入 var/run/.restart_requested；master restart watcher 会检测并"
                " spawn 一个 `digital-life restart` 子进程完成 stop + start（与 CLI 重启同语义，"
                "裸跑也自重启，无需 launchd/systemd）。",
        "restart_in_seconds": 5,
    })


async def _handle_toggle_instance_active(request: web.Request) -> web.Response:
    """POST /api/system/instances/{iid}/active —— 设置实例 active 状态（online/offline 切换）。

    Body: {active: bool, reason?: str}
    active=false 时 master 不会 spawn 该实例的子进程；active=true 时下次 master
    tick / restart 后会自动 spawn。

    副作用：会写 apps/{id}/config/app.yaml 的 active 字段。如果当前实例子进程
    正在跑，会请求 supervisor 把它 terminate（不强制 kill）。
    """
    iid = request.match_info["iid"]
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict) or "active" not in body:
        return web.json_response({"error": "field 'active' required in body"}, status=400)
    target_active = bool(body.get("active"))
    reason = str(body.get("reason") or "")

    try:
        from infrastructure.config import set_instance_active
        previous = is_instance_active(iid)
        set_instance_active(iid, target_active)
    except Exception as exc:
        logger.exception("set_instance_active failed")
        return web.json_response({"error": str(exc)}, status=500)

    # 同步 last_active.json + spawn / stop 子进程
    spawn_action = ""
    try:
        import json as _json
        from gateway.instance_supervisor import write_last_active
        path = get_project_root() / "var" / "run" / "last_active.json"
        existing = []
        if path.exists():
            try:
                existing = list(_json.loads(path.read_text(encoding="utf-8")).get("instances") or [])
            except Exception:
                existing = []

        if target_active and iid not in existing:
            # active=true → 加入列表 → 即时 spawn
            existing.append(iid)
            write_last_active(existing)
            sup = request.app.get("supervisor")
            if sup:
                import asyncio as _aio
                await sup._spawn(iid)
                spawn_action = f"实例已 spawn（pid 已启动）。"
            else:
                spawn_action = "已加入 last_active，下次重启后 spawn。"
        elif not target_active and iid in existing:
            # active=false → 从列表移除 → 立即停子进程
            existing.remove(iid)
            write_last_active(existing)
            sup = request.app.get("supervisor")
            if sup and hasattr(sup, "stop"):
                try:
                    await sup.stop(iid)
                    spawn_action = "实例子进程已停止。"
                except Exception:
                    spawn_action = "已从 last_active 移除，进程自然回收。"
            else:
                spawn_action = "已从 last_active 移除，进程自然回收。"
    except Exception as exc:
        spawn_action = f"last_active 同步失败（{exc}）；重启网关后生效。"

    return web.json_response({
        "ok": True,
        "instance_id": iid,
        "previous_active": previous,
        "active": target_active,
        "reason": reason,
        "hint": (
            f"app.yaml.active 已改为 {target_active}。{spawn_action}"
        ),
    })


async def _handle_delete_project(request: web.Request) -> web.Response:
    """DELETE /api/system/projects/{pid} —— 删除项目。

    物理删除 projects/{pid}/ 目录（含 project.yaml + deliverables 物理文件等）。
    Phase 4 (2026-06-24) 后该目录不再含 todos.db —— 项目 todos 一直在
    global_todos.db(`${pid}` 命名空间下)。删项目时给这些 todos 标 cancelled,
    不删除 row（保留审计）。

    若想归档而非删除,建议把 status 设为 archived（archive_project）。
    """
    pid = _safe_relative_name(request.match_info["pid"])
    if not pid:
        return web.json_response({"error": "invalid pid"}, status=400)
    project_dir = get_project_root() / "projects" / pid
    if not project_dir.exists():
        return web.json_response({"error": "not found"}, status=404)
    try:
        import shutil

        shutil.rmtree(project_dir)
    except Exception as exc:
        logger.exception("project delete failed")
        return web.json_response({"error": str(exc)}, status=500)

    # cancel 关联实例 todos —— 不删，设 cancelled 留痕
    cancelled_count = _cancel_todos_for_deleted_project(pid)
    return web.json_response({
        "ok": True,
        "id": pid,
        "todos_cancelled": cancelled_count,
        "hint": (
            f"项目已删除。关联的 {cancelled_count} 个待办已标记为 cancelled（保留记录）。"
            if cancelled_count
            else "项目已删除。无关联待办。"
        ),
    })


# ── 实例搬家：压缩包生成 / 加载（2026-11-07 zhp 拍板基座能力）──────────────

_IMPORT_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2GB 上传护栏（单用户日额度之外的第一道闸）


async def _handle_instance_export(request: web.Request) -> web.StreamResponse:
    """GET /api/system/instances/{iid}/export —— 打搬家压缩包并流式下发。

    .db 走 sqlite backup 快照，源实例在跑也安全（拿到调用时刻的一致截面）；
    真搬家前先停源是运维规程。llm_payload_dumps 等调试转储不入包（账本有记）。
    """
    import asyncio
    import os

    from infrastructure.config import get_instance_dir
    from infrastructure.instance_archive import (
        InstanceNotFoundError, export_instance,
    )

    iid = request.match_info["iid"]
    root = get_project_root()
    if not get_instance_dir(iid).is_dir():
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)

    fd, tmp = tempfile.mkstemp(prefix="dl-export-", suffix=".tgz")
    os.close(fd)
    tmp_path = Path(tmp)
    # 壳（WKWebView）没有可靠的 <a download>——单机版导出走引擎落桌面：
    # ?save=desktop 把包直接写到 ~/Desktop，?open=1 顺手在访达里揭示。
    save_desktop = (request.query.get("save") or "").lower() == "desktop"
    open_reveal = (request.query.get("open") or "") in ("1", "true")
    try:
        summary = await asyncio.to_thread(
            export_instance, root, iid, tmp_path)
        if save_desktop:
            from datetime import datetime as _dt
            desktop = Path.home() / "Desktop"
            desktop.mkdir(exist_ok=True)
            final = desktop / f"dl-instance-{iid[:8]}-{_dt.now():%Y%m%d-%H%M}.tgz"
            os.replace(tmp_path, final)
            if open_reveal:
                from infrastructure.platform_compat import reveal_in_file_manager

                reveal_in_file_manager(str(final))
            logger.info("实例导出落桌面 %s → %s（%s 文件）",
                        iid[:8], final.name, summary.get("files"))
            return web.json_response({
                "ok": True, "path": str(final),
                "files": summary.get("files"), "bytes": summary.get("bytes"),
            })
        stamp = summary.get("archive_bytes", 0)
        resp = web.StreamResponse(status=200)
        resp.headers["Content-Type"] = "application/gzip"
        resp.headers["Content-Length"] = str(stamp)
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="dl-instance-{iid[:8]}-{summary.get("files", 0)}f.tgz"')
        resp.headers["X-Instance-Files"] = str(summary.get("files", 0))
        await resp.prepare(request)
        with open(tmp_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                await resp.write(chunk)
        await resp.write_eof()
        logger.info("实例导出 %s → %s（%s 文件）", iid[:8], tmp_path.name, summary.get("files"))
        return resp
    except InstanceNotFoundError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    except Exception as exc:
        logger.exception("实例导出失败 %s", iid[:8])
        return web.json_response({"error": str(exc)}, status=500)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


async def _handle_instance_import(request: web.Request) -> web.Response:
    """POST /api/system/instances/import?as_iid=&force= —— 加载搬家压缩包。

    Body = 原始 tgz 字节流。落位后做订阅对账（application.instance_migration）：
    技能/MCP 工具/事件——目标环境有的直接用，没有的摘除订阅并出报告。
    目标实例在跑或目录已存在（未 force）→ 拒。
    """
    import asyncio
    import os

    from infrastructure.config import get_instance_dir, get_project_root
    from infrastructure.instance_archive import (
        ArchiveVerifyError, BadArchiveError, InstanceExistsError,
        is_safe_iid, load_instance_archive,
    )

    as_iid = (request.query.get("as_iid") or "").strip() or None
    if as_iid is not None and not is_safe_iid(as_iid):
        return web.json_response({"error": f"非法 as_iid: {as_iid}"}, status=400)
    force = (request.query.get("force") or "").lower() in ("1", "true")

    declared = request.content_length
    if declared is not None and declared > _IMPORT_MAX_BYTES:
        return web.json_response({"error": "包超过 2GB 上限"}, status=413)

    root = get_project_root()
    fd, tmp = tempfile.mkstemp(prefix="dl-import-", suffix=".tgz")
    os.close(fd)
    tmp_path = Path(tmp)
    received = 0
    try:
        with open(tmp_path, "wb") as f:
            while True:
                chunk = await request.content.read(1024 * 1024)
                if not chunk:
                    break
                received += len(chunk)
                if received > _IMPORT_MAX_BYTES:
                    return web.json_response({"error": "包超过 2GB 上限"}, status=413)
                f.write(chunk)
        if received == 0:
            return web.json_response({"error": "空包"}, status=400)

        # 预读包身份，做运行态/冲突前置检查（给客户端可读的错，而不是落位炸）
        from infrastructure.instance_archive import inspect_archive
        try:
            info = await asyncio.to_thread(inspect_archive, tmp_path)
        except (BadArchiveError, ArchiveVerifyError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        target_iid = as_iid or info.get("instance_id", "")
        sup = request.app.get("supervisor")
        if sup and hasattr(sup, "list_instances"):
            running = {r.get("instance_id") for r in sup.list_instances() if r.get("alive")}
            if target_iid in running:
                return web.json_response(
                    {"error": f"实例 {target_iid[:8]} 正在运行，先停再导入"}, status=409)
        from infrastructure.instance_archive import InstanceExistsError
        if get_instance_dir(target_iid).exists() and not force:
            return web.json_response(
                {"error": f"目标已存在 apps/{target_iid}（force=true 可覆盖）"}, status=409)

        from application.instance_migration import reconcile_imported_instance
        try:
            result = await asyncio.to_thread(
                load_instance_archive, tmp_path, root, as_iid=as_iid, force=force)
        except InstanceExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except ArchiveVerifyError as exc:
            return web.json_response({"error": f"对账失败：{exc}"}, status=422)
        except BadArchiveError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        reconcile = await asyncio.to_thread(
            reconcile_imported_instance,
            get_instance_dir(result.get("instance_id", "")), root)
        logger.info("实例导入 %s（%s 文件）对账: skills missing=%s",
                    result.get("instance_id", "")[:8], result.get("files"),
                    (reconcile.get("skills") or {}).get("missing"))
        return web.json_response({"ok": True, **result, "reconcile": reconcile})
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


async def _handle_delete_instance(request: web.Request) -> web.Response:
    """DELETE /api/system/instances/{iid} —— 彻底删除实例（不可恢复）。

    步骤：
      1. 校验 iid 在 registry 中存在
      2. 停子进程（graceful SIGTERM → SIGKILL 兜底，最多 10s）
      3. 从 var/run/last_active.json 移除条目
      4. 物理删除 apps/{id}/ 目录（含 state.db / runtime_log / memories /
         secrets.env / persona / config —— 全部不可恢复）

    不支持归档；如需保留请手动备份 apps/{id}/ 后再调本接口。
    """
    iid = request.match_info["iid"]
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)

    from infrastructure.config import get_instance_dir
    instance_dir = get_instance_dir(iid)
    # 二次检查：目录确实在 apps/ 下，防止 iid 是相对路径或绝对路径包含 ..
    try:
        apps_root = (get_project_root() / "apps").resolve()
        resolved = instance_dir.resolve()
        resolved.relative_to(apps_root)  # 抛 ValueError 表示越界
    except (ValueError, OSError):
        return web.json_response({"error": "invalid instance_id"}, status=400)
    if not instance_dir.exists():
        return web.json_response({"error": f"directory not found: {instance_dir}"}, status=404)

    stop_note = ""
    # 1. 停子进程
    sup = request.app.get("supervisor")
    if sup and hasattr(sup, "stop_instance"):
        try:
            stopped = await sup.stop_instance(iid)
            stop_note = "已停止" if stopped else "未运行"
        except Exception as exc:
            logger.warning("stop_instance %s failed during delete: %s", iid[:8], exc)
            stop_note = f"停止失败（{exc}），目录仍删除"

    # 2. 从 last_active.json 移除条目
    try:
        import json as _json
        from gateway.instance_supervisor import write_last_active
        path = get_project_root() / "var" / "run" / "last_active.json"
        existing: list[str] = []
        if path.exists():
            try:
                existing = list(_json.loads(path.read_text(encoding="utf-8")).get("instances") or [])
            except Exception:
                existing = []
        if iid in existing:
            existing.remove(iid)
            write_last_active(existing)
    except Exception as exc:
        logger.warning("last_active sync failed during delete: %s", exc)

    # 3. 物理删除 apps/{id}/ — 先统计大小用于反馈，再 rmtree
    size_note = ""
    try:
        import shutil
        total = 0
        for p in instance_dir.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        shutil.rmtree(instance_dir)
        size_note = f"已清理 {total / 1024 / 1024:.1f} MB"
    except Exception as exc:
        logger.exception("instance delete failed")
        return web.json_response({"error": str(exc)}, status=500)

    return web.json_response({
        "ok": True,
        "instance_id": iid,
        "process": stop_note,
        "disk": size_note,
        "hint": "实例已彻底删除：进程已停止、apps/{id}/ 目录已物理移除。",
    })


def _cancel_todos_for_deleted_project(pid: str) -> int:
    """Phase 4:global_todos.db 是单一真相,直接 SQL UPDATE。

    旧版遍历每个 apps/<id>/data/todos/todos.db(实例 backup),Phase 4 后这些 backup 已删。
    """
    try:
        from infrastructure.persistence.global_todos import get_global_todos_db
        db = get_global_todos_db()
        cur = db.execute(
            "UPDATE todos SET status = 'cancelled', updated_at = ? "
            "WHERE project_id = ? AND status NOT IN ('cancelled','done','completed')",
            (_now_iso(), pid),
        )
        cancelled = cur.rowcount
        db.commit()
        db.close()
        return cancelled
    except Exception:
        logger.exception("cancel todos for deleted project failed")
        return 0


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# ────────────────────────────────────────────────────────────────────────────
# Skills —— 市场目录 + 订阅
# ────────────────────────────────────────────────────────────────────────────


async def _handle_skills_catalog(request: web.Request) -> web.Response:
    """GET /api/system/skills —— 全局技能目录（来自 interfaces/skills + shared/skills）。

    每条目：name / scope (system|shared) / description（从 SKILL.md 取第一段）/ path。
    可选 query ``?iid=xxx``：在该实例下，额外补 ``subscribed: bool`` 字段。
    """
    iid = (request.query.get("iid") or "").strip()
    # 契约v2 E1: iid 白名单校验——短iid/typo 静默返回全 False 的坑，入参即挡
    if iid and iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)
    catalog = _build_skills_catalog()
    if iid:
        subscribed = _read_instance_skills(iid)
        for item in catalog:
            item["subscribed"] = item["name"] in subscribed

    return web.json_response({"skills": catalog, "skill_count": len(catalog)})


def _skills_enabled_registry_path() -> Path:
    return get_project_root() / "data" / "skills_enabled.json"


def _load_skills_enabled() -> dict[str, bool]:
    """全局技能启用电台：{\"scope/name\": enabled}。缺省 = 启用。"""
    try:
        raw = json.loads(_skills_enabled_registry_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_skills_enabled(state: dict[str, bool]) -> None:
    path = _skills_enabled_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_skills_catalog() -> list[dict[str, Any]]:
    """扫描 interfaces/skills/ + shared/skills/ + apps/*/skills/ 三层拼成 catalog。

    - system: interfaces/skills（框架内置）
    - shared: shared/skills（跨实例共享，实例自建共享也落这里）
    - personal: apps/<iid>/skills（实例私有自建，owner 标来源实例——其他实例
      也可订阅挂载，市场里可见可管）
    每条带 enabled（全局启用开关，data/skills_enabled.json，缺省 true）。
    """
    root = get_project_root()
    catalog: list[dict[str, Any]] = []
    enabled_state = _load_skills_enabled()

    def _add(scope: str, entry: Path, owner: dict[str, str] | None = None) -> None:
        # personal 同名技能按 owner 区分（三个实例各有 retail_query，互不影响）
        key = f"{scope}/{owner['id'][:8]}/{entry.name}" if owner else f"{scope}/{entry.name}"
        item = {
            "name": entry.name,
            "scope": scope,
            "description": _extract_skill_description(entry),
            "path": str(entry.relative_to(root)),
            "global_key": key,
            "enabled": enabled_state.get(key, True),
        }
        if owner:
            item["owner_id"] = owner["id"]
            item["owner_name"] = owner["name"]
        catalog.append(item)

    for scope, base in (("system", root / "interfaces" / "skills"),
                        ("shared", root / "shared" / "skills")):
        if not base.exists() or not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name.startswith("_"):
                continue
            _add(scope, entry)

    system_names = {i["name"] for i in catalog if i["scope"] == "system"}

    # personal：实例自建技能进市场（owner 标注），供其他实例订阅挂载
    apps_dir = root / "apps"
    if apps_dir.is_dir():
        registry = _load_registry() or {}
        for app_entry in sorted(apps_dir.iterdir()):
            if not app_entry.is_dir() or app_entry.name.startswith("."):
                continue
            meta = registry.get(app_entry.name) or {}
            owner = {"id": app_entry.name, "name": str(meta.get("display_name") or app_entry.name[:8])}
            skills_base = app_entry / "skills"
            if not skills_base.is_dir():
                continue
            for entry in sorted(skills_base.iterdir()):
                if not entry.is_dir():
                    continue
                if entry.name.startswith(".") or entry.name.startswith("_"):
                    continue
                # 内置技能同名拷贝不进目录（2026-11-11 zhp"为啥有重复的 skill"：
                # 历史出厂拷贝落过实例 skills/，system 层已有同名权威——目录里
                # 再列就是同屏三份。内置唯一权威=interfaces/skills，实例目录只
                # 放自建；装载不受影响（system 层照常挂载））
                if entry.name in system_names:
                    continue
                _add("personal", entry, owner=owner)
    return catalog


def _extract_skill_description(skill_dir: Path) -> str:
    """从 SKILL.md 提取 description：优先 front matter 的 description 字段，
    没有则用首段非标题文本。上限 160 字符。
    """
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        return ""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except Exception:
        return ""
    # 1. 优先解析 front matter 的 description
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end > 0:
            front = text[3:end]
            for line in front.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("description:"):
                    desc = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                    if desc:
                        return desc[:160]
    # 2. fallback：首段非标题、非空行
    in_front = text.startswith("---")
    for ln in text.splitlines():
        stripped = ln.strip()
        if not stripped:
            continue
        if stripped == "---":
            in_front = not in_front
            continue
        if in_front:
            continue
        if stripped.startswith("#"):
            continue
        return stripped[:160]
    return ""


# ══ 内置事件唤醒模板编辑（2026-11-11 zhp：模块中心改「事件与模块」）════════
# 全局层 = config/event_templates_override.yaml（event_registry 读时并入，
# 出厂 yaml 升级安全）；实例层 = app.yaml prompts_override（渲染时优先）。

async def _handle_event_templates_list(request: web.Request) -> web.Response:
    """GET /api/system/event-templates —— 内置事件模板清单（全局层）。

    每条：type_id / display_name / description / trigger_description /
    prompt（当前全局生效值）/ default_prompt（出厂）/ overridden（用户改过）。
    实例层另走 /api/app/instances/{iid}/event-templates。
    """
    from domain.lifecycle.event_registry import (
        get_user_template_overrides, get_factory_prompt,
    )
    overrides = get_user_template_overrides()
    items = []
    for d in list_event_types():
        factory = get_factory_prompt(d.type_id)
        ov = (overrides.get(d.type_id) or {}).get("wake_prompt", "")
        # 提示层同构暴露（2026-12-03 双通道）：note=行为引导，装配时现算不落历史
        factory_note = get_factory_prompt(d.type_id, layer="note")
        ov_note = (overrides.get(d.type_id) or {}).get("note", "")
        items.append({
            "type_id": d.type_id,
            "display_name": d.display_name,
            "description": d.description,
            "trigger_description": d.trigger_description,
            "prompt": ov or factory,
            "default_prompt": factory,
            "overridden": bool(ov),
            "note": ov_note or factory_note,
            "default_note": factory_note,
            "note_overridden": bool(ov_note),
        })
    return web.json_response({"ok": True, "templates": items})


async def _handle_event_template_put(request: web.Request) -> web.Response:
    """PUT /api/system/event-templates/{type_id} —— 保存全局模板覆写。

    body {"prompt": str, "note": str}（至少一个；双通道 2026-12-03）；
    某层空 = 该层恢复出厂。写后热生效。
    """
    from domain.lifecycle.event_registry import set_user_template_override
    type_id = request.match_info["type_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    prompt = data.get("prompt")
    note = data.get("note")
    if prompt is None and note is None:
        return web.json_response({"ok": False, "reason": "prompt/note 至少一个"}, status=400)
    if note is None and (prompt is None or not str(prompt).strip()):
        ok = set_user_template_override(type_id, "")
        return web.json_response({"ok": ok, "hint": "已恢复出厂模板" if ok else "未知事件类型"},
                                 status=200 if ok else 404)
    if not set_user_template_override(
            type_id,
            None if prompt is None else str(prompt),
            None if note is None else str(note)):
        return web.json_response({"ok": False, "reason": "未知事件类型"}, status=404)
    return web.json_response({"ok": True, "hint": "已保存 · 立即生效（无需重启）"})


def _read_instance_skills(iid: str) -> set[str]:
    """读 apps/{iid}/config/app.yaml 的 skills 列表。

    schema 兼容 list[str] 和 list[{name, enabled, ...}] 双形态。
    """
    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(iid)
    if not path.exists():
        return set()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        items = raw.get("skills") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return set()
        out: set[str] = set()
        for item in items:
            if isinstance(item, str):
                out.add(item.strip())
            elif isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                enabled = item.get("enabled", True)
                # enabled=False 的不视为订阅；老 list[str] 默认全部 enabled=True
                if name and enabled:
                    out.add(name)
        return out
    except Exception:
        return set()


def _classify_skill_for_instance(iid: str, skill: str) -> dict[str, Any] | None:
    """契约 v2 订阅校验②③：判定 name 对该实例是否可订阅。

    返回 None = 可订阅；返回 dict = 拒绝（404 not subscribable / 409 他人 personal）。
    - 可订阅 = 本实例 personal ∪ shared ∪ system 至少一处命中（loader 同解析序）
    - 仅命中其他实例 personal = 409 引导显式转 shared
    """
    catalog = _build_skills_catalog()
    hits = [s for s in catalog if s["name"] == skill]
    if not hits:
        return {
            "status": 404,
            "reason": f"not subscribable: skill '{skill}' not found "
                      f"in personal(iid)/shared/system（挡 typo 僵尸订阅）",
        }
    for s in hits:
        if s["scope"] in ("system", "shared"):
            return None
        if s["scope"] == "personal" and s.get("owner_id") == iid:
            return None
    owners = sorted({str(s.get("owner_name") or str(s.get("owner_id"))[:8]) for s in hits})
    return {
        "status": 409,
        "reason": f"personal skill of {', '.join(owners)}, 请其 owner 移入 shared 后再订阅",
    }


def _find_skill_by_key(gkey: str) -> Path | None:
    """按 global_key 在 catalog 里定位技能目录（校验存在 + 限项目根内）。"""
    catalog = _build_skills_catalog()
    match = next((x for x in catalog if x["global_key"] == gkey), None)
    if match is None:
        return None
    root = get_project_root()
    p = (root / match["path"]).resolve()
    if not str(p).startswith(str(root.resolve())):
        return None
    return p if p.is_dir() else None


async def _handle_skill_content(request: web.Request) -> web.Response:
    """GET /api/system/skills/content?key=<global_key> —— 技能 SKILL.md 原文。"""
    gkey = (request.query.get("key") or "").strip()
    skill_dir = _find_skill_by_key(gkey)
    if skill_dir is None:
        return web.json_response({"error": "skill not found"}, status=404)
    skill_md = skill_dir / "SKILL.md"
    content = skill_md.read_text(encoding="utf-8") if skill_md.exists() else ""
    return web.json_response({
        "global_key": gkey, "path": str(skill_dir), "content": content,
    })


async def _handle_skill_reveal(request: web.Request) -> web.Response:
    """POST /api/system/skills/reveal —— 在系统文件管理器里定位技能目录。"""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    gkey = str(body.get("global_key") or "").strip()
    skill_dir = _find_skill_by_key(gkey)
    if skill_dir is None:
        return web.json_response({"error": "skill not found"}, status=404)
    # 各平台的文件管理器定位收口在兼容层（访达 / 资源管理器）——此前非 macOS
    # 直接拒绝，Windows 上这个入口是死的
    from infrastructure.platform_compat import reveal_in_file_manager

    reveal_in_file_manager(str(skill_dir))
    return web.json_response({"ok": True, "path": str(skill_dir)})


async def _handle_skill_global_toggle(request: web.Request) -> web.Response:
    """POST /api/system/skills/toggle —— 全局启用/停用一个技能。

    Body: {"scope": "system|shared|personal", "name": "...", "enabled": bool}
    停用后技能对全系统不可挂载（catalog 里标 enabled=false，订阅侧禁用）；
    恢复启用即回。状态存 data/skills_enabled.json（运行时态，不入 git）。
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    gkey = str(body.get("global_key") or "").strip()
    if not gkey:
        return web.json_response({"error": "global_key is required"}, status=400)
    enabled = bool(body.get("enabled", True))

    catalog = _build_skills_catalog()
    match = next((s for s in catalog if s["global_key"] == gkey), None)
    if match is None:
        return web.json_response({"error": f"skill {gkey} not found"}, status=404)

    state = _load_skills_enabled()
    state[match["global_key"]] = enabled
    _save_skills_enabled(state)
    return web.json_response({"ok": True, "global_key": match["global_key"], "enabled": enabled})


async def _handle_skill_subscribe(request: web.Request) -> web.Response:
    """POST /api/system/skills/subscribe —— 给实例订阅 / 取消订阅技能。

    Body: {"instance_id": "...", "skill": "name", "subscribed": bool}
    写回 app.yaml 的 skills 列表（保持 list[str] 形态，简单可控；后续可升级为 list[dict]）。
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)

    iid = str(body.get("instance_id") or "").strip()
    skill = str(body.get("skill") or "").strip()
    subscribed = bool(body.get("subscribed", True))
    if not iid or not skill:
        return web.json_response(
            {"error": "instance_id and skill are required"}, status=400
        )
    if iid not in (_load_registry() or {}):
        return web.json_response({"error": f"unknown instance: {iid}"}, status=404)

    # 契约 v2 校验②③（订阅方向校验；取消免校验——允许清理历史僵尸订阅）
    if subscribed:
        verdict = _classify_skill_for_instance(iid, skill)
        if verdict is not None:
            body = {"error": verdict["reason"]}
            if verdict["status"] == 409:
                body["hint"] = verdict["reason"]
            return web.json_response(body, status=verdict["status"])

    try:
        current = _read_instance_skills(iid)
        if subscribed:
            current.add(skill)
        else:
            current.discard(skill)
        _patch_instance_app_yaml(iid, {"skills": sorted(current)})
    except Exception as exc:
        logger.exception("skill subscribe failed")
        return web.json_response({"error": str(exc)}, status=500)

    return web.json_response(
        {
            "ok": True,
            "instance_id": iid,
            "skill": skill,
            "subscribed": subscribed,
            "skills": sorted(current),
        }
    )


# ────────────────────────────────────────────────────────────────────────────
# Registry —— 系统层注册：shared 技能 / shared 工具
# 2026-11-06 · zhp 拍板：技能注册 / tool 注册是通用配置，实例抽屉只订阅；
# 落点复用 domain/capability 三层设计的 shared 层（shared/skills、shared/tools，
# 所有实例可见可订），load_registered_tools 本就扫 shared manifest——
# 注册即热载进各实例工具面，实例侧启停走既有白名单。
# ────────────────────────────────────────────────────────────────────────────

_REGISTRY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")


def _shared_skills_dir() -> Path:
    return get_project_root() / "shared" / "skills"


def _parse_skill_zip(raw: bytes) -> tuple[str, list[tuple[str, bytes]]]:
    """技能 zip → (技能名, [(相对路径, 字节)])。校验失败抛 ValueError（信息可直显）。

    单一来源：实例私有上传（app_config_routes）与系统层上传共用本函数。
    """
    import io
    import zipfile

    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("zip 请 ≤2MB")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        raise ValueError("不是合法 zip")
    skill_md_entry = None
    for info in zf.infolist():
        n = info.filename
        if n.endswith("/") or n.startswith("__MACOSX"):
            continue
        if n.lstrip("./").startswith("/") or ".." in n.split("/"):
            raise ValueError(f"zip 内有不安全路径: {n}")
        if n.lstrip("./").split("/")[-1] == "SKILL.md" and skill_md_entry is None:
            skill_md_entry = info
    if skill_md_entry is None:
        raise ValueError("zip 内未找到 SKILL.md")
    md = zf.read(skill_md_entry).decode("utf-8", errors="replace")
    m = re.search(r"^---[\s\S]*?name:\s*([A-Za-z0-9][A-Za-z0-9_-]*)", md)
    if not m:
        raise ValueError("SKILL.md frontmatter 需含 name: 技能名")
    name = m.group(1).lower()
    if not _REGISTRY_NAME_RE.fullmatch(name):
        raise ValueError(f"技能名不合法: {name}")
    files: list[tuple[str, bytes]] = []
    for info in zf.infolist():
        if info.filename.endswith("/") or info.filename.startswith("__MACOSX"):
            continue
        rel = info.filename.lstrip("./")
        if not rel:
            continue
        files.append((rel, zf.read(info)))
    zf.close()
    return name, files


async def _handle_registry_skill_get(request: web.Request) -> web.Response:
    """GET /api/system/skills/registry/{name} —— shared 技能 SKILL.md 原文（编辑器数据源）。"""
    name = request.match_info["name"]
    if not _REGISTRY_NAME_RE.fullmatch(name):
        return web.json_response({"ok": False, "reason": "bad skill name"}, status=400)
    skill_md = _shared_skills_dir() / name / "SKILL.md"
    if not skill_md.exists():
        return web.json_response({"ok": False, "reason": "技能不存在"}, status=404)
    return web.json_response({"ok": True, "name": name, "content": skill_md.read_text(encoding="utf-8")})


async def _handle_registry_skill_put(request: web.Request) -> web.Response:
    """PUT /api/system/skills/registry/{name} —— 新建/保存 shared 技能 SKILL.md。"""
    name = request.match_info["name"]
    if not _REGISTRY_NAME_RE.fullmatch(name):
        return web.json_response(
            {"ok": False, "reason": "技能名需 2-48 位小写字母/数字/-_"}, status=400)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    content = str(data.get("content") or "")
    if not content.strip():
        return web.json_response({"ok": False, "reason": "内容不能为空"}, status=400)
    if len(content) > 200_000:
        return web.json_response({"ok": False, "reason": "内容过长（>200k）"}, status=400)
    skill_dir = _shared_skills_dir() / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    return web.json_response(
        {"ok": True, "name": name, "hint": "已保存 · 各实例可在配置抽屉订阅"})


async def _handle_registry_skill_delete(request: web.Request) -> web.Response:
    """DELETE /api/system/skills/registry/{name} —— 删除 shared 技能（目录级）。

    不连带清各实例 app.yaml 订阅：残留名字无害（加载端跳过缺失目录），
    避免删除时跨实例批量改写。
    """
    import shutil

    name = request.match_info["name"]
    if not _REGISTRY_NAME_RE.fullmatch(name):
        return web.json_response({"ok": False, "reason": "bad skill name"}, status=400)
    skill_dir = _shared_skills_dir() / name
    if not skill_dir.is_dir():
        return web.json_response({"ok": False, "reason": "技能不存在"}, status=404)
    shutil.rmtree(skill_dir)
    return web.json_response({"ok": True, "name": name})


async def _handle_registry_skill_upload(request: web.Request) -> web.Response:
    """POST /api/system/skills/registry/upload —— 上传 zip 到 shared 技能层。

    与实例私有上传同语义（zip ≤2MB、frontmatter 定名、路径穿越防护），
    校验逻辑单一来源 _parse_skill_zip。
    """
    post = await request.post()
    f = post.get("file")
    if f is None or not hasattr(f, "read"):
        return web.json_response({"ok": False, "reason": "缺少 zip 文件"}, status=400)
    try:
        name, files = _parse_skill_zip(f.read())
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    skill_dir = _shared_skills_dir() / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    for rel, blob in files:
        dest = skill_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
    return web.json_response(
        {"ok": True, "skill": name, "files": len(files),
         "hint": "已上传 · 各实例可在配置抽屉订阅"})


async def _handle_registry_tools_list(request: web.Request) -> web.Response:
    """GET /api/system/custom-tools —— shared 自定义工具清单（含源码，编辑器数据源）。"""
    from domain.capability.store import _read_manifest, resolve_manifest_path

    root = get_project_root()
    manifest = root / resolve_manifest_path("shared", "tools", instance_id="")
    data = _read_manifest(manifest)
    items = []
    for t in data.get("items", []):
        code = ""
        rel = t.get("file") or ""
        if rel:
            p = root / rel
            if p.exists():
                code = p.read_text(encoding="utf-8")
        items.append({
            "name": t.get("name") or "",
            "description": t.get("description") or "",
            "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            "code": code,
        })
    return web.json_response({"ok": True, "tools": items})


async def _handle_registry_tool_put(request: web.Request) -> web.Response:
    """PUT /api/system/custom-tools/{name} —— 注册/保存 shared 自定义工具。

    与实例私有工具同一落点 domain.capability.register_tool，scope=shared；
    立即热载，所有实例下次唤醒进入工具面（实例侧白名单控制启停）。
    """
    from domain.capability.lifecycle import register_tool

    name = request.match_info["name"]
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", name):
        return web.json_response(
            {"ok": False, "reason": "工具名需 2-32 位小写字母/数字/下划线，字母开头"}, status=400)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    description = str(data.get("description") or "").strip()
    code = str(data.get("code") or "").strip()
    if not description:
        return web.json_response({"ok": False, "reason": "description 不能为空"}, status=400)
    if not code:
        return web.json_response({"ok": False, "reason": "code 不能为空"}, status=400)
    try:
        parameters = data.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(parameters, dict):
            raise ValueError
        json.dumps(parameters)   # 必须可 JSON 序列化（进 manifest 与 schema）
    except Exception:
        return web.json_response({"ok": False, "reason": "parameters 需为 JSON Schema 对象"}, status=400)
    result = register_tool(
        name=name, description=description, parameters=parameters, code=code, scope="shared",
    )
    if not result.get("ok"):
        return web.json_response({"ok": False, "reason": result.get("reason", "注册失败")}, status=400)
    return web.json_response(
        {"ok": True, "name": f"app_{name}", "hint": "已注册 · 各实例工具面可见，白名单控制启停"})


def _local_yaml_path() -> Path:
    return get_project_root() / "config" / "local.yaml"


def _read_mcp_servers() -> dict[str, dict[str, Any]]:
    """读 local.yaml 的 mcp.servers 段（缺段返回空 dict）。"""
    try:
        path = _local_yaml_path()
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        servers = (data.get("mcp") or {}).get("servers") or {}
        return {str(k): v for k, v in servers.items() if isinstance(v, dict)}
    except Exception:  # noqa: BLE001 — 配置损坏等同无 MCP
        return {}


def _write_mcp_servers(servers: dict[str, dict[str, Any]]) -> None:
    """全量读改写 local.yaml 的 mcp.servers 段（其余段落原样保留）。"""
    path = _local_yaml_path()
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mcp = data.get("mcp") if isinstance(data.get("mcp"), dict) else {}
    mcp["servers"] = servers
    data["mcp"] = mcp
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _reload_mcp_tools() -> dict[str, Any]:
    from interfaces.tools.mcp_tools import reload_mcp_tools

    return reload_mcp_tools()


# ── CLI 注册（2026-12-02 CLI 接入管线：罗列目录 + 自定义，local.yaml clis 段）──

# 推荐目录（罗列区静态清单）：installed 由 which 即时探测；install/setup 给人与 TA
_CLI_CATALOG: list[dict[str, str]] = [
    {"key": "lark", "name": "飞书 CLI", "emoji": "🐦", "desc": "飞书开放平台 2500+ API：IM/文档/日历/审批/多维表格",
     "command": "lark-cli", "install": "npm install -g @larksuite/cli",
     "setup": "lark-cli config init（App ID/Secret）· auth login 走用户身份"},
    {"key": "gh", "name": "GitHub CLI", "emoji": "🐙", "desc": "GitHub 操作：PR/issue/release/仓库管理",
     "command": "gh", "install": "brew install gh", "setup": "gh auth login"},
    {"key": "pandoc", "name": "Pandoc", "emoji": "📄", "desc": "文档格式转换：md/html/docx/pdf/epub",
     "command": "pandoc", "install": "brew install pandoc"},
    {"key": "yt-dlp", "name": "yt-dlp", "emoji": "📹", "desc": "视频下载与元数据",
     "command": "yt-dlp", "install": "brew install yt-dlp"},
    {"key": "ffmpeg", "name": "FFmpeg", "emoji": "🎬", "desc": "音视频转码/剪辑/抽帧",
     "command": "ffmpeg", "install": "brew install ffmpeg"},
    {"key": "jq", "name": "jq", "emoji": "⚙️", "desc": "JSON 加工查询",
     "command": "jq", "install": "brew install jq"},
]


def _read_clis() -> dict[str, dict[str, Any]]:
    """读 local.yaml 的 clis 段（缺段返回空 dict）。"""
    try:
        path = _local_yaml_path()
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        clis = data.get("clis") or {}
        return {str(k): v for k, v in clis.items() if isinstance(v, dict)}
    except Exception:  # noqa: BLE001 — 配置损坏等同无自定义 CLI
        return {}


def _write_clis(clis: dict[str, dict[str, Any]]) -> None:
    """全量读改写 local.yaml 的 clis 段（其余段落原样保留）。"""
    path = _local_yaml_path()
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data["clis"] = clis
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _cli_installed(cmd: str) -> bool:
    """管理面（master）装态探测：PATH 不可赖，走公共解析（含常见 bin 扫描）。"""
    from domain.capability.cli_index import resolve_cli_path

    return bool(resolve_cli_path(cmd))


async def _handle_clis_list(request: web.Request) -> web.Response:
    """GET /api/system/clis —— 罗列目录（推荐+配置条目，installed 即时探测）。"""
    configured = _read_clis()
    items: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()
    for key, cfg in configured.items():
        cmd = str(cfg.get("command") or key)
        seen_cmds.add(cmd)
        items.append({
            "key": key, "name": str(cfg.get("name") or key),
            "desc": str(cfg.get("desc") or ""), "command": cmd,
            "install": str(cfg.get("install") or ""),
            "setup": str(cfg.get("setup") or ""),
            "auth": str(cfg.get("auth") or ""),
            "emoji": str(cfg.get("emoji") or ""),
            "installed": _cli_installed(cmd), "source": "config",
        })
    for item in _CLI_CATALOG:
        if item["command"] in seen_cmds:
            continue
        items.append({**item, "installed": _cli_installed(item["command"]),
                      "source": "catalog"})
    return web.json_response({"ok": True, "clis": items})


async def _handle_cli_put(request: web.Request) -> web.Response:
    """PUT /api/system/clis/{key} —— 新建/保存自定义 CLI 条目（下个 wake 进索引）。"""
    import shutil as _sh

    key = request.match_info["key"]
    if not _MCP_NAME_RE.fullmatch(key):
        return web.json_response(
            {"ok": False, "reason": "标识需 2-32 位小写字母/数字/-_"}, status=400)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    command = str(data.get("command") or "").strip()
    desc = str(data.get("desc") or "").strip()
    if not command or not desc:
        return web.json_response(
            {"ok": False, "reason": "command（可执行名）与 desc（给 TA 的说明）必填"}, status=400)
    cfg: dict[str, Any] = {"command": command, "desc": desc}
    for opt in ("install", "setup", "name"):
        v = str(data.get(opt) or "").strip()
        if v:
            cfg[opt] = v
    clis = _read_clis()
    clis[key] = cfg
    _write_clis(clis)
    return web.json_response({
        "ok": True, "key": key,
        "installed": _cli_installed(command),
        "hint": "下个 wake 进 TA 的 CLI 索引；装法/凭据引导在 sense_capabilities 可见。",
    })


async def _handle_cli_delete(request: web.Request) -> web.Response:
    """DELETE /api/system/clis/{key} —— 移除自定义条目（本机 CLI 本体不动）。"""
    key = request.match_info["key"]
    clis = _read_clis()
    if key not in clis:
        return web.json_response({"ok": False, "reason": f"条目不存在: {key}"}, status=404)
    del clis[key]
    _write_clis(clis)
    return web.json_response({"ok": True, "hint": "下个 wake 起从 TA 的索引消失；已装的本体不受影响。"})


async def _handle_cli_auto_register(request: web.Request) -> web.Response:
    """POST /api/system/clis/auto-register —— 给名字/安装命令，自动装+登记。

    心智模型（2026-12-02 zhp 定案）：自定义 CLI 不该让用户当配置工程师——
    ①裸命令名（jq）：已装=直接登记；未装=按 brew→npm 自动试装
    ②安装命令（brew install pandoc / npm i -g @larksuite/cli）：跑装法→识别可执行名→登记
    登记写 local.yaml clis 段（装法留档供换机重装），下个 wake 进 TA 索引。
    命令来自用户本机设置页输入（登录态内自主行为），执行面与 /install 同一
    cli_env 环境；目录内已有的命令不重复登记（返回目录条目即可）。
    """
    import asyncio
    import re as _re
    import shlex
    import subprocess

    from domain.capability.cli_index import cli_env, resolve_cli_path
    from infrastructure.platform_compat import hidden_console_kwargs

    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    raw = str(data.get("input") or "").strip()
    forced_key = str(data.get("key") or "").strip()
    if not raw:
        return web.json_response({"ok": False, "reason": "填 CLI 名或安装命令"}, status=400)

    async def _run(cmd: str, timeout: int = 600) -> tuple[bool, str, str]:
        try:
            parts = shlex.split(cmd)
        except ValueError as exc:
            return False, f"命令解析失败: {exc}", ""
        try:
            proc = await asyncio.to_thread(
                subprocess.run, parts,
                capture_output=True, text=True, timeout=timeout, env=cli_env(),
                **hidden_console_kwargs())
        except subprocess.TimeoutExpired:
            return False, f"安装超时（{timeout}s）", ""
        except FileNotFoundError as exc:
            return False, f"命令不可用: {exc}", ""
        if proc.returncode != 0:
            tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-300:]
            return False, f"失败: {tail or '无输出'}", ""
        return True, "", cmd

    def _slug(n: str) -> str:
        return _re.sub(r"[^a-z0-9_-]+", "-", n.lower()).strip("-")

    used_cmd = ""
    if " " in raw:
        # 安装命令模式：跑装法 → 从参数里猜可执行名（去 flag/版本号/@scope 变体）
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            return web.json_response({"ok": False, "reason": f"命令解析失败: {exc}"}, status=400)
        ok, msg, used = await _run(raw)
        used_cmd = used
        if not ok:
            return web.json_response({"ok": False, "phase": "install", "reason": msg}, status=400)
        skip = {"sudo", "brew", "npm", "pip3", "apt", "apt-get", "install", "add",
                "i", "-g", "--global", "-y", "--yes", "-A", "--save", "--save-dev"}
        cands: list[str] = []
        for t in tokens:
            if t.startswith("-") or t in skip:
                continue
            base = t.split("=")[0]
            cands.append(base)
            if "/" in base:
                scope, _, pkg = base.rpartition("/")
                cands.append(pkg)
                cands.append(f"{scope.lstrip('@')}-{pkg}")
        name = next((c for c in cands if resolve_cli_path(c)), "")
        if not name:
            return web.json_response({"ok": False, "phase": "resolve",
                "reason": "装好了但没识别出可执行名——在终端确认命令名后，用「＋」填它"}, status=400)
    else:
        # 裸名模式：已装直接登记；未装按可用包管理器自动试装
        if not _re.fullmatch(r"[A-Za-z0-9@/._-]+", raw):
            return web.json_response({"ok": False, "reason": "名字含不支持的字符"}, status=400)
        name = raw
        if not resolve_cli_path(name):
            ok, msg = False, ""
            for mgr, fmt in (("brew", "brew install {n}"), ("npm", "npm install -g {n}")):
                if not resolve_cli_path(mgr):
                    continue
                ok, msg, used_cmd = await _run(fmt.format(n=name))
                if ok and resolve_cli_path(name):
                    break
                ok = False
            if not resolve_cli_path(name):
                reason = msg or "brew/npm 都不可用——本机暂无自动安装通道，请在终端手装后填名字"
                return web.json_response({"ok": False, "phase": "install", "reason": reason}, status=400)

    # 目录内已有的命令不重复登记
    hit = next((c for c in _CLI_CATALOG if c["command"] == name), None)
    if hit:
        return web.json_response({"ok": True, "key": hit["key"], "name": name,
            "installed": True, "used_cmd": "", "hint": "已在能力目录中，无需登记。"})

    key = forced_key or _slug(name)
    if not key:
        return web.json_response({"ok": False, "reason": "命令需要是可执行名（字母数字）"}, status=400)
    clis = _read_clis()
    cfg = clis.get(key) or {}
    cfg.setdefault("command", name)
    if used_cmd:
        cfg["install"] = used_cmd  # 装法留档：换机/重装时目录行「安装」按钮可复用
    clis[key] = cfg
    _write_clis(clis)
    return web.json_response({"ok": True, "key": key, "name": name,
        "installed": bool(resolve_cli_path(name)), "used_cmd": used_cmd,
        "hint": "下个 wake 进 TA 的 CLI 索引。"})


async def _handle_cli_install(request: web.Request) -> web.Response:
    """POST /api/system/clis/{key}/install —— 能力链一键跑完（2026-12-02 最简交互）。

    链：装本体（已装跳过）→ setup_cmd 非交互初始化（声明即跑，须幂等）→
    auth=device_flow 且未授权 → 自动发起授权流程。命令来源受控：只执行
    配置/目录里声明的内容，不接受请求体传命令。
    返回 auth 段（status=url/user_code）时前端负责打开授权页并轮询徽章。
    """
    import asyncio
    import shlex
    import subprocess

    from domain.capability.cli_index import cli_env
    from infrastructure.platform_compat import hidden_console_kwargs

    key = request.match_info["key"]
    cfg = _read_clis().get(key) or next(
        (c for c in _CLI_CATALOG if c["key"] == key), None)
    if not cfg:
        return web.json_response({"ok": False, "reason": f"条目不存在: {key}"}, status=404)
    command = str(cfg.get("command") or key)
    steps: list[str] = []

    async def _run(label: str, cmd: str, timeout: int) -> tuple[bool, str]:
        try:
            parts = shlex.split(cmd)
        except ValueError as exc:
            return False, f"{label}命令解析失败: {exc}"
        try:
            proc = await asyncio.to_thread(
                subprocess.run, parts,
                capture_output=True, text=True, timeout=timeout, env=cli_env(),
                **hidden_console_kwargs())
        except subprocess.TimeoutExpired:
            return False, f"{label}超时（{timeout}s）"
        except FileNotFoundError as exc:
            return False, f"{label}不可用: {exc}"
        if proc.returncode != 0:
            tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-300:]
            return False, f"{label}失败: {tail or '无输出'}"
        return True, ""

    # ① 装本体（已装跳过）
    installed = _cli_installed(command)
    install_cmd = str(cfg.get("install") or "").strip()
    if not installed and install_cmd:
        ok, msg = await _run("安装", install_cmd, 600)
        if not ok:
            return web.json_response({"ok": False, "phase": "install", "reason": msg}, status=400)
        steps.append("install")
        installed = _cli_installed(command)
    # ② 非交互初始化（setup_cmd 可执行声明；setup 字段仍是给人看的引导文案）
    setup_cmd = str(cfg.get("setup_cmd") or "").strip()
    if setup_cmd and installed:
        ok, msg = await _run("初始化", setup_cmd, 120)
        if not ok:
            return web.json_response({"ok": False, "phase": "setup", "reason": msg}, status=400)
        steps.append("setup")
    # ③ 授权（CLI 自带两段式授权约定：--no-wait --json / --device-code）
    auth = None
    if str(cfg.get("auth") or "") == "device_flow" and not _lark_user_authorized():
        d = await _lark_flow_start()
        if d.get("ok"):
            auth = {"status": "pending", "url": d["url"], "user_code": d["user_code"]}
            steps.append("auth")
        else:
            return web.json_response(
                {"ok": False, "phase": "auth", "reason": d.get("reason", "发起失败")}, status=400)
    return web.json_response({
        "ok": True, "installed": installed, "steps": steps, "auth": auth,
    })


async def _handle_skill_install(request: web.Request) -> web.Response:
    """POST /api/system/skills/install —— 从外部源装技能包（git 仓库/.md 直链/本地路径）。"""
    import asyncio

    from domain.capability import lifecycle

    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    source = str(data.get("source") or "").strip()
    scope = str(data.get("scope") or "shared").strip()
    if not source:
        return web.json_response({"ok": False, "reason": "source 必填"}, status=400)
    result = await asyncio.to_thread(
        lifecycle.install_skill_from_source,
        source=source, scope=scope if scope in {"shared", "personal", "project"} else "shared",
    )
    return web.json_response(result, status=200 if result.get("ok") else 400)


async def _handle_mcp_servers_list(request: web.Request) -> web.Response:
    """GET /api/system/mcp-servers —— MCP 服务清单 + 引擎内已注册工具数。

    密钥（headers/env 值）不回显，只返回有无布尔——机器级凭据不出引擎。
    """
    from interfaces.tools import ensure_loaded
    from interfaces.tools.registry import registry as tool_registry

    ensure_loaded()
    servers = []
    for name, cfg in _read_mcp_servers().items():
        prefix = f"mcp_{name}_"
        tool_names = sorted(
            n for n in tool_registry.get_all_tool_names() if n.startswith(prefix))
        servers.append({
            "name": name,
            "transport": cfg.get("transport") or ("http" if cfg.get("url") else "stdio"),
            "url": cfg.get("url") or "",
            "command": cfg.get("command") or "",
            "args": cfg.get("args") or [],
            "has_headers": bool(cfg.get("headers")),
            "has_env": bool(cfg.get("env")),
            "tool_count": len(tool_names),
            "tools": tool_names,
            "extra_keys": sorted(
                k for k in cfg
                if k not in {"transport", "url", "headers", "command", "args", "env"}),
        })
    return web.json_response({"ok": True, "servers": servers})


_MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


async def _handle_mcp_server_put(request: web.Request) -> web.Response:
    """PUT /api/system/mcp-servers/{name} —— 新建/保存 MCP 服务，写后热载。

    Body {"transport": "http"|"stdio", "url", "headers", "command", "args", "env"}。
    headers/env 为可选拒绝回显字段：body 未带该键 = 保留原值（编辑时只想改
    url 不动鉴权头）；带 null/空 = 清除。
    """
    name = request.match_info["name"]
    if not _MCP_NAME_RE.fullmatch(name):
        return web.json_response(
            {"ok": False, "reason": "服务名需 2-32 位小写字母/数字/-_"}, status=400)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    transport = str(data.get("transport") or "").strip()
    if transport not in {"http", "stdio"}:
        return web.json_response({"ok": False, "reason": "transport 需 http 或 stdio"}, status=400)
    cfg: dict[str, Any] = {"transport": transport}
    if transport == "http":
        url = str(data.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return web.json_response({"ok": False, "reason": "http 传输需合法 url"}, status=400)
        cfg["url"] = url
    else:
        command = str(data.get("command") or "").strip()
        if not command:
            return web.json_response({"ok": False, "reason": "stdio 传输需 command"}, status=400)
        cfg["command"] = command
        args = data.get("args")
        if isinstance(args, list) and args:
            cfg["args"] = [str(a) for a in args]
    # headers/env：键不在 body → 保留原值；在 body 且为空 → 清除
    current = _read_mcp_servers().get(name, {})
    for secret_key in ("headers", "env"):
        if secret_key in data:
            v = data.get(secret_key)
            if isinstance(v, dict) and v:
                cfg[secret_key] = {str(k): str(val) for k, val in v.items() if str(val).strip()}
        elif secret_key in current:
            cfg[secret_key] = current[secret_key]
    # 高级键：open_via（开门工具，工具组形态）/ exclude_tools / description_notes /
    # instance_hidden / service_only——同一个约定：body 没带 → 保留原值；带了以 body
    # 为准（空值 = 清除）
    for key, kind in (("open_via", "text"), ("exclude_tools", "list"), ("description_notes", "dict"),
                      ("instance_hidden", "bool"), ("service_only", "bool")):
        if key not in data:
            continue
        value = data.get(key)
        if kind == "text":
            value = str(value or "").strip()
        elif kind == "bool":
            value = bool(value)
        elif not isinstance(value, list if kind == "list" else dict):
            value = None
        if value or isinstance(value, bool):
            cfg[key] = value
    servers = _read_mcp_servers()
    # 其余键（含 module=<id> 归属标记）原样保留；body 点到过的键以 body 为准
    body_keys = set(data)
    for k, v in current.items():
        if k not in {"transport", "url", "headers", "command", "args", "env"} and k not in body_keys:
            cfg.setdefault(k, v)
    servers[name] = cfg
    _write_mcp_servers(servers)
    result = _reload_mcp_tools()
    return web.json_response({
        "ok": True, "name": name, "tools": result.get("tools", 0),
        "failed": result.get("failed", []),
        "hint": "已保存并热载进引擎工具面 · 实例在工具面白名单里启停",
    })


async def _handle_mcp_server_delete(request: web.Request) -> web.Response:
    """DELETE /api/system/mcp-servers/{name} —— 删除并热载。"""
    name = request.match_info["name"]
    servers = _read_mcp_servers()
    if name not in servers:
        return web.json_response({"ok": False, "reason": "服务不存在"}, status=404)
    del servers[name]
    _write_mcp_servers(servers)
    result = _reload_mcp_tools()
    return web.json_response({"ok": True, "name": name, "tools": result.get("tools", 0)})


def _normalize_mcp_entry(cfg: Any) -> dict[str, Any] | None:
    """Claude/Cursor 风格条目 → 本地 mcp.servers 条目。

    type/transport 兼容：stdio→stdio；http/sse/streamableHttp→http。
    command/args/env/url/headers 直传；其余键原样保留。
    """
    if not isinstance(cfg, dict) or not cfg:
        return None
    t = str(cfg.get("transport") or cfg.get("type") or "").strip().lower()
    if not t:
        # Claude Desktop 的 stdio 条目常不写 type——按字段推断
        t = "http" if cfg.get("url") else ("stdio" if cfg.get("command") else "")
    if t in ("http", "sse", "streamablehttp", "streamable_http", "streamable-http", "url"):
        out = {"transport": "http", "url": str(cfg.get("url") or "")}
        if not out["url"].startswith(("http://", "https://")):
            return None
    elif t == "stdio":
        out = {"transport": "stdio", "command": str(cfg.get("command") or "")}
        if not out["command"]:
            return None
        args = cfg.get("args")
        if isinstance(args, list) and args:
            out["args"] = [str(a) for a in args]
    else:
        return None
    for key in ("headers", "env"):
        if isinstance(cfg.get(key), dict) and cfg[key]:
            out[key] = {str(k): str(v) for k, v in cfg[key].items() if str(v).strip()}
    for k, v in cfg.items():
        if k not in out and k not in ("transport", "type", "url", "command", "args", "headers", "env"):
            out[k] = v
    return out


async def _handle_mcp_servers_import(request: web.Request) -> web.Response:
    """POST /api/system/mcp-servers/import —— 粘贴 JSON 一键导入（一键填写）。

    接受三种形态：①完整 {"mcpServers": {...}}；②{服务名: cfg} 映射；
    ③单个服务配置（需 name 键）。逐条 _normalize_mcp_entry 校验，
    全部合法才落盘并热载（部分失败则整体不动，返回逐条原因）。
    """
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "reason": "不是合法 JSON"}, status=400)
    raw = data.get("json") if isinstance(data, dict) and "json" in data else data
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            return web.json_response({"ok": False, "reason": f"JSON 解析失败：{exc}"}, status=400)
    if not isinstance(raw, dict):
        return web.json_response({"ok": False, "reason": "需为 JSON 对象"}, status=400)
    if "mcpServers" in raw and isinstance(raw["mcpServers"], dict):
        raw = raw["mcpServers"]
    # 单服务形态：带 type/transport/command/url 键即视为一个条目
    _single_hint = ("transport", "type", "command", "url")
    if "name" in raw and any(k in raw for k in _single_hint):
        name = str(raw.get("name") or "").strip()
        if not name:
            return web.json_response({"ok": False, "reason": "单服务导入需 name 键"}, status=400)
        raw = {name: {k: v for k, v in raw.items() if k != "name"}}
    if not raw or not isinstance(raw, dict):
        return web.json_response({"ok": False, "reason": "没有可导入的服务"}, status=400)

    normalized: dict[str, dict[str, Any]] = {}
    failed: list[dict[str, str]] = []
    _MCP_KEY = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
    for name, cfg in raw.items():
        name = str(name).strip()
        if not _MCP_KEY.fullmatch(name):
            failed.append({"name": name, "reason": "服务名需 2-32 位小写字母/数字/-_"})
            continue
        entry = _normalize_mcp_entry(cfg)
        if entry is None:
            failed.append({"name": name, "reason": "缺少 url(http) 或 command(stdio)"})
            continue
        normalized[name] = entry
    if failed:
        return web.json_response({
            "ok": False, "reason": "部分条目不合法，未导入（修正后重试）", "failed": failed,
        }, status=400)
    servers = _read_mcp_servers()
    servers.update(normalized)
    _write_mcp_servers(servers)
    result = _reload_mcp_tools()
    return web.json_response({
        "ok": True, "imported": sorted(normalized), "tools": result.get("tools", 0),
        "failed": result.get("failed", []),
        "hint": "已导入并热载",
    })


async def _handle_mcp_server_test(request: web.Request) -> web.Response:
    """POST /api/system/mcp-servers/{name}/test —— 现场连接枚举工具（不计入注册表）。"""
    name = request.match_info["name"]
    servers = _read_mcp_servers()
    if name not in servers:
        return web.json_response({"ok": False, "reason": "服务不存在（先保存再测试）"}, status=404)
    from interfaces.tools.async_utils import run_async
    from infrastructure import mcp_client

    try:
        tools = run_async(mcp_client.list_server_tools(name), timeout=30.0)
    except Exception as exc:  # noqa: BLE001 — 连接失败是常态，信息直显
        return web.json_response({"ok": False, "reason": f"连接失败：{exc}"})
    return web.json_response({
        "ok": True, "name": name, "tool_count": len(tools),
        "tools": [t.get("name") or "" for t in tools],
    })


async def _handle_registry_tool_delete(request: web.Request) -> web.Response:
    """DELETE /api/system/custom-tools/{name} —— 删除 shared 自定义工具。"""
    from interfaces.tools.registry import registry as tool_registry
    from domain.capability.store import _read_manifest, _write_manifest, resolve_manifest_path

    name = request.match_info["name"]
    manifest = get_project_root() / resolve_manifest_path("shared", "tools", instance_id="")
    data = _read_manifest(manifest)
    before = len(data.get("items", []))
    data["items"] = [it for it in data.get("items", []) if it.get("name") != name]
    if len(data["items"]) == before:
        return web.json_response({"ok": False, "reason": "工具不存在"}, status=404)
    _write_manifest(manifest, data)
    p = get_project_root() / "shared" / "tools" / f"{name}.py"
    if p.exists():
        p.unlink()
    try:
        tool_registry.deregister(f"app_{name}")
    except Exception:
        pass
    return web.json_response({"ok": True, "name": name})


# ────────────────────────────────────────────────────────────────────────────
# Event types —— 注册表 CRUD（config/event-packages/{type_id}/manifest.yaml）
# ────────────────────────────────────────────────────────────────────────────


_ALLOWED_MANIFEST_KEYS = (
    "type_id",
    "display_name",
    "trigger_type",
    "prompt",
    "allowed_tools",
    "context_policy",
    "auth_policy",
)


async def _handle_list_event_types(request: web.Request) -> web.Response:
    """GET /api/system/event-types —— 合并两个事实源：

    1) config/event-packages/{type_id}/manifest.yaml（前端 CRUD 写入的、简化 schema）
    2) config/event_types.yaml（运行时事实源，完整 schema 含 wake_prompt/context_policy）

    每条返回统一字段；来自 schema (2) 的标 ``origin: legacy_yaml``，前端展示时
    区分"运行时事件 / 待迁移事件"。返回字段：

      origin:
        - "manifest"     —— 来自 event-packages/manifest.yaml（可前端 CRUD）
        - "legacy_yaml"  —— 来自 event_types.yaml（运行时事实源，前端只读，
                            迁移后变 "manifest"）
    """
    manifest_items = []
    packages = _event_packages_dir()
    if packages.exists():
        for manifest in sorted(packages.glob("*/manifest.yaml")):
            item = _read_event_manifest(manifest)
            item["origin"] = "manifest"
            manifest_items.append(item)

    legacy_items = _read_legacy_event_types()
    manifest_keys = {it["type_id"] for it in manifest_items}
    legacy_only = [it for it in legacy_items if it["type_id"] not in manifest_keys]
    for it in legacy_only:
        it["origin"] = "legacy_yaml"

    items = manifest_items + legacy_only

    # 生态模块归属元数据（specs/ecosystem-module-mechanism.md §2 全归属）：
    # 注册表在内存权威（含运行时动态注册）；取不到时按命名空间前缀兜底
    for it in items:
        tid = it.get("type_id", "")
        try:
            from domain.lifecycle.event_registry import module_of_event_type

            m = module_of_event_type(tid)
        except Exception:
            m = None
        it["module"] = m if m and m != "base" else (tid.split(".", 1)[0] if "." in tid else "base")

    # 出厂隐藏清单（2026-11-05 单机版打包）：config/event_types_hidden.yaml
    # {hidden: [type_id, ...]}。物理保留注册（vitality 等服务仍硬 emit 这些
    # kind，物理删除会在 emit 侧 validate 崩），只从管理清单/订阅 UI 隐藏
    # ——包内带此文件，开发环境不带即全量可见。
    hidden_path = get_project_root() / "config" / "event_types_hidden.yaml"
    if hidden_path.is_file():
        try:
            raw = yaml.safe_load(hidden_path.read_text(encoding="utf-8")) or {}
            hidden = {str(x) for x in (raw.get("hidden") or [])}
            if hidden:
                items = [it for it in items if it["type_id"] not in hidden]
            # 展示顺序（2026-11-07 zhp："以对话框的事件类型为主"）：order 列表
            # 里的类型按序前置，未列出的按原相对顺序缀后。仅 UI 排序，
            # 同一文件门控——开发环境无此文件即原序全量。
            order = [str(x) for x in (raw.get("order") or [])]
            if order:
                rank = {tid: i for i, tid in enumerate(order)}
                items = sorted(items, key=lambda it: rank.get(it["type_id"], len(order)))
        except Exception:
            logger.warning("event_types_hidden.yaml read failed, showing all", exc_info=True)

    return web.json_response({
        "event_types": items,
        "count": len(items),
        "manifest_count": len(manifest_items),
        "legacy_count": len(legacy_only),
    })


def _read_legacy_event_types() -> list[dict[str, Any]]:
    """从 config/event_types.yaml 读取，转成 manifest 兼容字段。

    2026-11-06 并入 config/module_event_types.yaml（生态模块网关动态注册
    的持久层，specs/ecosystem-module-mechanism.md §1）——同一转换。
    """
    out: list[dict[str, Any]] = []
    for path in (
        get_project_root() / "config" / "event_types.yaml",
        get_project_root() / "config" / "module_event_types.yaml",
    ):
        out.extend(_convert_event_types_yaml(path))
    return out


def _convert_event_types_yaml(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    types = raw.get("event_types") if isinstance(raw, dict) else None
    if not isinstance(types, dict):
        return []
    out: list[dict[str, Any]] = []
    for tid, body in types.items():
        if not isinstance(body, dict):
            continue
        # legacy 字段都成 list 转 csv 给前端
        tools = body.get("allowed_tools") or []
        if isinstance(tools, list):
            tools_str = ",".join(str(t) for t in tools)
        else:
            tools_str = str(tools)
        cp = body.get("context_policy") or {}
        cp_str = ",".join(f"{k}={v}" for k, v in cp.items()) if isinstance(cp, dict) else str(cp)
        out.append({
            "type_id": tid,
            "display_name": str(body.get("display_name") or "").strip(),
            "trigger_type": str(body.get("trigger_type") or "").strip(),
            "prompt": _truncate(body.get("wake_prompt") or "", 200),
            "description": _truncate(body.get("description") or "", 120),
            "allowed_tools": [t.strip() for t in tools_str.split(",") if t.strip()],
            "context_policy": cp_str[:200],
            "auth_policy": "",
            "path": f"config/{path.name}",
        })
    return out


def _truncate(text: Any, n: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= n else s[:n] + "…"


async def _handle_create_event_type(request: web.Request) -> web.Response:
    """POST /api/system/event-types —— 新建 event-package。

    Body: {type_id, display_name, trigger_type, prompt, allowed_tools?, context_policy?, auth_policy?}
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)
    type_id = str(body.get("type_id") or "").strip()
    if not type_id:
        return web.json_response({"error": "type_id required"}, status=400)
    safe_type = _safe_relative_name(type_id)
    if not safe_type:
        return web.json_response({"error": "invalid type_id"}, status=400)

    packages = _event_packages_dir()
    target = packages / safe_type / "manifest.yaml"
    if target.exists():
        return web.json_response(
            {"error": f"event type {safe_type} already exists"}, status=409
        )

    try:
        manifest = _build_manifest_dict(body, safe_type)
        _write_event_manifest(target, manifest)
    except Exception as exc:
        logger.exception("create event type failed")
        return web.json_response({"error": str(exc)}, status=500)
    return web.json_response({"ok": True, "event_type": _read_event_manifest(target)})


async def _handle_update_event_type(request: web.Request) -> web.Response:
    """PUT /api/system/event-types/{type_id} —— 更新或创建 manifest。"""
    type_id = _safe_relative_name(request.match_info["type_id"])
    if not type_id:
        return web.json_response({"error": "invalid type_id"}, status=400)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected JSON object"}, status=400)

    target = _event_packages_dir() / type_id / "manifest.yaml"
    try:
        existing = _read_event_manifest(target) if target.exists() else {}
        merged = {**existing, **{k: v for k, v in body.items() if k in _ALLOWED_MANIFEST_KEYS and v is not None}}
        merged["type_id"] = type_id  # type_id 不可改
        _write_event_manifest(target, merged)
    except Exception as exc:
        logger.exception("update event type failed")
        return web.json_response({"error": str(exc)}, status=500)
    return web.json_response({"ok": True, "event_type": _read_event_manifest(target)})


async def _handle_delete_event_type(request: web.Request) -> web.Response:
    """DELETE /api/system/event-types/{type_id} —— 删除 event-package 目录。"""
    type_id = _safe_relative_name(request.match_info["type_id"])
    if not type_id:
        return web.json_response({"error": "invalid type_id"}, status=400)
    target_dir = _event_packages_dir() / type_id
    if not target_dir.exists():
        return web.json_response({"error": "not found"}, status=404)
    try:
        import shutil

        shutil.rmtree(target_dir)
    except Exception as exc:
        logger.exception("delete event type failed")
        return web.json_response({"error": str(exc)}, status=500)
    return web.json_response({"ok": True, "type_id": type_id})


def _event_packages_dir() -> Path:
    return get_project_root() / "config" / "event-packages"


def _safe_relative_name(name: str) -> str:
    """Sanitize a path segment to prevent directory traversal."""
    cleaned = "".join(c for c in name.strip() if c.isalnum() or c in ("-", "_"))
    if not cleaned or cleaned in (".", ".."):
        return ""
    return cleaned


def _build_manifest_dict(body: dict[str, Any], type_id: str) -> dict[str, Any]:
    manifest: dict[str, Any] = {"type_id": type_id}
    for key in _ALLOWED_MANIFEST_KEYS:
        if key == "type_id":
            continue
        if key in body and body[key] is not None:
            value: Any
            if key == "allowed_tools":
                tools = body[key]
                if isinstance(tools, list):
                    value = ",".join(str(t).strip() for t in tools if str(t).strip())
                else:
                    value = str(tools).strip()
            elif key == "context_policy":
                cp = body[key]
                if isinstance(cp, dict):
                    value = ",".join(f"{k}={v}" for k, v in cp.items())
                else:
                    value = str(cp).strip()
            else:
                value = str(body[key]).strip()
            if value:
                manifest[key] = value
    return manifest


def _write_event_manifest(target: Path, manifest: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    text_lines = []
    for key in _ALLOWED_MANIFEST_KEYS:
        if key in manifest and manifest[key] not in (None, ""):
            text_lines.append(f"{key}: {manifest[key]}")
    target.write_text("\n".join(text_lines) + "\n", encoding="utf-8")


def _read_event_manifest(manifest_path: Path) -> dict[str, Any]:
    """读 manifest.yaml，schema 宽容：缺失字段补空串。"""
    data: dict[str, Any] = {}
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict):
            data = raw
    except Exception:
        pass
    return {
        "type_id": str(data.get("type_id") or manifest_path.parent.name).strip(),
        "display_name": str(data.get("display_name") or "").strip(),
        "trigger_type": str(data.get("trigger_type") or "").strip(),
        "prompt": str(data.get("prompt") or "").strip(),
        "allowed_tools": [
            t.strip() for t in str(data.get("allowed_tools") or "").split(",") if t.strip()
        ],
        "context_policy": str(data.get("context_policy") or "").strip(),
        "auth_policy": str(data.get("auth_policy") or "").strip(),
        "path": str(manifest_path.relative_to(get_project_root())),
    }


# ────────────────────────────────────────────────────────────────────────────
# 静态资源：实例 avatar / 动图
# ────────────────────────────────────────────────────────────────────────────


async def _handle_instance_asset(request: web.Request) -> web.Response:
    """GET /employee/{iid}/assets/{filename} —— 服务实例 assets 目录。

    路径已被 router 模式限定：filename 不能含 ``..``（aiohttp 默认灌入失败），
    这里再做一次 contained_path 校验防越界。
    """
    iid = request.match_info["iid"]
    filename = request.match_info["filename"]
    assets_dir = get_project_root() / "apps" / iid / "assets"
    # 防 traversal：filename 内合法字符以外的拒绝
    if not _is_safe_filename(filename):
        return web.json_response({"error": "invalid filename"}, status=400)
    file_path = (assets_dir / filename).resolve()
    try:
        contained = assets_dir.resolve()
        file_path.relative_to(contained)
    except ValueError:
        return web.json_response({"error": "out of bounds"}, status=400)
    if not file_path.is_file():
        return web.json_response({"error": "not found"}, status=404)
    return web.FileResponse(file_path)


def _is_safe_filename(filename: str) -> bool:
    if not filename:
        return False
    if "/" in filename or "\\" in filename or ".." in filename:
        return False
    return True


def _make_static_handler(file_path: Path):
    """Build a handler that serves a fixed static file."""
    async def _handler(request: web.Request) -> web.Response:
        return web.FileResponse(file_path)
    return _handler


# ────────────────────────────────────────────────────────────────────────────
# SPA fallback：send index.html for client-side routes
# ────────────────────────────────────────────────────────────────────────────


def _spa_index_path() -> Path:
    """前端 dist 根。和 employee_console_routes._web_root() 同一定位逻辑。"""
    return (
        get_project_root()
        / "interfaces"
        / "web"
        / "employee-console"
        / "dist"
        / "index.html"
    )


async def _handle_spa(request: web.Request) -> web.Response:
    """serve SPA index.html — client router takes over from there."""
    index = _spa_index_path()
    if not index.exists():
        return web.json_response(
            {"error": "frontend dist not built. run `npm run build` in interfaces/web/employee-console"},
            status=503,
        )
    return web.FileResponse(index)


async def _handle_spa_root_redirect(request: web.Request) -> web.Response:
    """/instance → /instance（router 会自己重定向到 overview，无 aid 也会去选择默认实例）。"""
    # 不做 redirect，直接服务 SPA，让前端 vue-router 决定（通常 redirect to /system 默认入口）
    return await _handle_spa(request)


async def _handle_root_redirect(request: web.Request) -> web.Response:
    """/ → /system（默认入口）。"""
    raise web.HTTPFound("/system")


# ============ V6 微信全接管 (itchat Web 协议) ============

# ── 飞书用户身份（Device Flow 授权；2026-12-02）───────────────────────────────
# 授权后 lark-cli 拿 user_access_token（钥匙串存储），TA 即可以用户身份调
# 飞书 API（如代用户发消息）。交互与电脑控制授权同款：产品内发起 → 跳授权
# 页确认 → 回产品等状态自动变绿。

_LARK_AUTH: dict[str, Any] = {
    "status": "idle", "url": "", "user_code": "", "device_code": "",
    "started_at": 0.0, "error": "",
}


def _lark_cli_bin() -> str:
    from domain.capability.cli_index import resolve_cli_path

    hit = resolve_cli_path("lark-cli")
    if not hit:
        raise FileNotFoundError("本机未找到 lark-cli（PATH 与常见安装位都扫过）")
    return hit


def _lark_user_authorized() -> bool:
    """auth status 的 identities.user 在位 = 已拿用户身份。"""
    import subprocess

    try:
        from domain.capability.cli_index import cli_env
        from infrastructure.platform_compat import hidden_console_kwargs

        proc = subprocess.run(
            [_lark_cli_bin(), "auth", "status"],
            capture_output=True, text=True, timeout=15, env=cli_env(),
            **hidden_console_kwargs())
        data = json.loads(proc.stdout or "{}")
        user = (data.get("identities") or {}).get("user") or {}
        return bool(user.get("available")) or user.get("status") == "ready"
    except Exception:  # noqa: BLE001 — 未装/未配置都视为未授权
        return False


async def _lark_flow_start() -> dict[str, Any]:
    """发起 Device Flow（540s 内 pending 复用同一流程）+ 后台线程等待确认。

    返回 {"ok": True, url, user_code}；失败返回 {"ok": False, reason}。
    FileNotFoundError/TimeoutExpired 直接上抛（调用方按需映射）。
    供授权端点与 CLI 安装链（auth=device_flow）共用。
    """
    import asyncio
    import subprocess
    import time

    if _LARK_AUTH["status"] == "pending" and time.time() - _LARK_AUTH["started_at"] < 540:
        return {"ok": True, "url": _LARK_AUTH["url"], "user_code": _LARK_AUTH["user_code"]}
    from domain.capability.cli_index import cli_env
    from infrastructure.platform_compat import hidden_console_kwargs

    bin_path = _lark_cli_bin()
    proc = await asyncio.to_thread(
        subprocess.run, [bin_path, "auth", "login", "--no-wait", "--json"],
        capture_output=True, text=True, timeout=30, env=cli_env(),
        **hidden_console_kwargs())
    if proc.returncode != 0:
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-200:]
        return {"ok": False, "reason": f"lark-cli 发起失败: {tail or '无输出'}"}
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "reason": "device flow 发起失败"}
    if not data.get("verification_url") or not data.get("device_code"):
        return {"ok": False, "reason": "device flow 响应不完整"}
    user_code = str(data.get("user_code") or "")
    if not user_code:  # lark-cli 不单独给码时从授权 URL query 解出
        from urllib.parse import parse_qs, urlparse

        q = parse_qs(urlparse(data["verification_url"]).query)
        user_code = (q.get("user_code") or [""])[0]
    _LARK_AUTH.update({
        "status": "pending", "url": data["verification_url"],
        "user_code": user_code,
        "device_code": data["device_code"], "started_at": time.time(), "error": ""})
    _start_waiter(bin_path, data["device_code"])
    return {"ok": True, "url": data["verification_url"], "user_code": user_code}


def _start_waiter(bin_path: str, device_code: str) -> None:
    """后台线程跑 --device-code 等用户确认（完成/过期回写 _LARK_AUTH）。"""
    import subprocess
    import threading

    from domain.capability.cli_index import cli_env as _ce
    from infrastructure.platform_compat import hidden_console_kwargs

    def _wait() -> None:
        try:
            p = subprocess.run(
                [bin_path, "auth", "login", "--device-code", device_code, "--json"],
                capture_output=True, text=True, timeout=660, env=_ce(),
                **hidden_console_kwargs())
            if p.returncode == 0:
                _LARK_AUTH["status"] = "done"
            else:
                _LARK_AUTH["status"] = "error"
                _LARK_AUTH["error"] = ((p.stderr or "") + (p.stdout or "")).strip()[:300]
        except Exception as exc:  # noqa: BLE001
            _LARK_AUTH["status"] = "error"
            _LARK_AUTH["error"] = str(exc)[:300]

    threading.Thread(target=_wait, daemon=True).start()


async def _handle_lark_auth_start(request: web.Request) -> web.Response:
    """POST /api/system/lark/auth/start —— 发起 Device Flow 并后台等待确认。"""
    import subprocess  # except 匹配子句在异常传播时求值，名字必须在本作用域
    try:
        d = await _lark_flow_start()
    except FileNotFoundError:
        return web.json_response({"ok": False, "reason": "本机未安装 lark-cli（先在能力目录安装）"}, status=400)
    except subprocess.TimeoutExpired:
        return web.json_response({"ok": False, "reason": "发起超时，请重试"}, status=504)
    return web.json_response({
        "ok": True, "status": "pending", "url": d["url"],
        "user_code": d["user_code"], "expires_in": 600})


async def _handle_lark_auth_status(request: web.Request) -> web.Response:
    """GET /api/system/lark/auth/status —— 流程状态 + 用户身份在位探测。"""
    import time

    st = {k: v for k, v in _LARK_AUTH.items() if k != "device_code" and k != "started_at"}
    st["user_authorized"] = _lark_user_authorized()
    if _LARK_AUTH["status"] == "pending":
        st["expires_in"] = max(0, int(600 - (time.time() - _LARK_AUTH["started_at"])))
    return web.json_response({"ok": True, **st})
