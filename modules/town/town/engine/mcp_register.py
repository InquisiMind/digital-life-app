"""模块与 MCP server 登记（计划决策 9）：幂等；token 只显示一次，落 data/token。

首次启动：POST /api/modules（登记模块与 town.event，频控 600/分）；
已注册但本地 token 丢失 → rotate 取新 token。然后 PUT mcp-servers/town
把本模块的 /mcp 端点写进机器级 MCP 配置（引擎热载工具面）。
"""

from __future__ import annotations

import logging

import town.config as config
import town.world.events as events
from town.engine.http import EngineError, request

logger = logging.getLogger("town.register")

MODULE_ID = "town"
RATE_LIMIT = 600


def ensure_module() -> str:
    """确保模块已注册，返回可用 token（失败抛 EngineError）。"""
    existing = None
    try:
        listing = request("GET", "/api/modules")
        for rec in (listing or {}).get("modules") or []:
            if rec.get("id") == MODULE_ID:
                existing = rec
                break
    except EngineError:
        existing = None  # 列表失败按未注册处理（注册接口自会报错）

    token = _read_token()
    if existing and token:
        return token
    if existing:
        # token 丢失：换一把（明文仅此一次，随即落盘）
        result = request("POST", f"/api/modules/{MODULE_ID}/rotate")
        token = str((result or {}).get("token") or "")
    else:
        result = request("POST", "/api/modules", body={
            "name": MODULE_ID,
            "events": [{"id": events.EVENT_TYPE,
                        "wake_prompt": events.WAKE_PROMPT,
                        "payload_schema": events.PAYLOAD_SCHEMA,
                        "description": "小镇沙盒：开场/时段/搭话/异变/触发/对抗/结局统一载荷"}],
            "author": "006-town-sandbox",
            "version": "0.1.0",
            "description": "小镇沙盒：一句话定义世界，居民实例在沙盒里生活",
            "rate_limit": RATE_LIMIT,
        })
        token = str((result or {}).get("token") or "")
    if not token:
        raise EngineError("模块注册未返回 token")
    tp = config.token_path()
    tp.write_text(token, encoding="utf-8")
    tp.chmod(0o600)
    logger.info("town module registered, token saved to %s", tp)
    return token


def ensure_mcp_server(port: int) -> None:
    """PUT mcp-servers/town —— 幂等（同值重写无害），写后引擎热载。"""
    url = f"http://127.0.0.1:{port}/mcp"
    request("PUT", f"/api/system/mcp-servers/{MODULE_ID}",
            body={"transport": "http", "url": url}, timeout=120.0)


def _read_token() -> str:
    try:
        return config.token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
