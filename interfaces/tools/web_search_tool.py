"""web_search — 联网检索（本机 SearXNG 聚合，开源免费本地优先，2026-12-01 zhp 拍板）。

前任实现：博查 API（需要 key）→ 退役；更早系统爬虫版历史仅 1 次 → 退役。
现状：直调本机 SearXNG（~/tools/searxng，端口 8888，JSON API）。
SearXNG 侧引擎账本：duckduckgo 可用；bing 模板失配 0 条、baidu 接口反爬
（antiFlag 风控）——修复挂账，聚合基建已就绪。

服务起法（源码直跑，无容器）：
  cd ~/tools/searxng && SEARXNG_SETTINGS_PATH=$PWD/searxng/settings_local.yml \
    PYTHONPATH=$PWD nohup ./venv/bin/python -c \
    "from searx.webapp import app; app.run(host='127.0.0.1', port=8888, threaded=True)"

服务不可达：返回引导性错误（不炸会话），模型可回落 mcp_ddg_search。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger("digital_life.web_search")

_SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888")


def _handle_web_search(args: dict[str, Any], **_) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        from interfaces.tools.registry import tool_error

        return tool_error("query is required")
    try:
        num = max(1, min(10, int(args.get("num") or 5)))
    except (TypeError, ValueError):
        num = 5

    import httpx

    try:
        # trust_env=False：目标是本机 SearXNG，macOS 系统代理开着时 httpx 会把
        # 127.0.0.1 也送进 Clash（httpx 不读系统例外清单）——白绕一圈且多一跳故障点。
        r = httpx.get(
            f"{_SEARXNG_URL}/search",
            params={"q": query, "format": "json", "language": "zh-CN"},
            timeout=20.0,
            trust_env=False,
        )
        r.raise_for_status()
        data = r.json()
    except Exception as e:  # noqa: BLE001 — 服务不可达给引导性错误
        logger.warning("web_search SearXNG unreachable: %s", e)
        from interfaces.tools.registry import tool_error

        return tool_error(
            f"本机检索服务（SearXNG）不可达：{type(e).__name__}。可回落 mcp_ddg_search。"
        )

    results = []
    for item in (data.get("results") or [])[:num]:
        results.append(
            {
                "title": str(item.get("title") or "")[:120],
                "url": str(item.get("url") or "")[:300],
                "snippet": str(item.get("content") or "")[:220],
                "engine": item.get("engine"),
            }
        )
    out: dict[str, Any] = {"ok": True, "query": query, "count": len(results), "results": results}
    unresp = data.get("unresponsive_engines") or []
    if unresp:
        out["note"] = f"部分引擎异常: {unresp}"
    from interfaces.tools.registry import tool_result

    # tool_result 自带 json.dumps——传 dict；传已序列化字符串会双重编码
    return tool_result(out)


def register(registry=None) -> None:
    from interfaces.tools.registry import registry as reg

    target = registry or reg
    target.register(
        name="web_search",
        toolset="research",
        schema={
            "name": "web_search",
            "description": (
                "联网搜索（本机 SearXNG 聚合引擎，开源本地栈）。查事实/新闻/资料，"
                "返回标题+链接+摘要。中文 query 直接用中文。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "num": {"type": "integer", "description": "返回条数，默认 5，最多 10"},
                },
                "required": ["query"],
            },
        },
        handler=_handle_web_search,
        check_fn=lambda: True,
        emoji="🔎",
        description="网页搜索（SearXNG 聚合）",
    )


register()  # import 副作用：随模块装载自动注册
