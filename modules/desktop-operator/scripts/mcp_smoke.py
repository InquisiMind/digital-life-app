"""MCP 联调：用官方客户端把 `python -m desktop_operator mcp` 当子进程拉起来，握手、列工具、逐个调用。

默认只读（状态、会话、读消息、事件、急停类工具不在其中）。带 --send 才真的往「文件传输助手」发一条带标记的消息，
然后用同一个 client_msg_id 再发一次，确认不会发第二遍。输出里名单外的会话名本来就是掩码。

用法（仓库根目录）：.venv/bin/python modules/desktop-operator/scripts/mcp_smoke.py [--send]
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FTS = "文件传输助手"


def show(title: str, result) -> dict:
    data = result.structuredContent
    if data is None:
        data = json.loads(result.content[0].text)
    print(f"[{title}] isError={result.isError} → {json.dumps(data, ensure_ascii=False)[:600]}")
    return data


async def main(send: bool) -> int:
    # 子进程的环境默认是精简过的（不带 PYTHONPATH），要自己把 src 传进去
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src") + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
    server = StdioServerParameters(command=sys.executable, args=["-m", "desktop_operator", "mcp"], cwd=str(ROOT), env=env)
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            hello = await session.initialize()
            print(f"[initialize] {hello.serverInfo.name} instructions={len(hello.instructions or '')} 字")
            tools = await session.list_tools()
            print(f"[tools] {[tool.name for tool in tools.tools]}")
            send_schema = next(tool.inputSchema for tool in tools.tools if tool.name == "wechat_send_message")
            assert "confirm" not in send_schema["properties"], send_schema
            status = show("wechat_status", await session.call_tool("wechat_status", {}))
            assert status["ok"] and status["result"]["wechat"]["available"], status
            assert status.get("preview") is True, "调通的 wechat_status 要带 preview=true：宿主靠它放出工具组"
            capture = status["result"].get("capture") or {}
            print(f"[截图] 常驻服务：{capture}")
            assert capture.get("mode") != "in-process", "常驻服务在本进程里直接截图：这会卡住同一个解释器的别的进程"
            sessions = show("wechat_sessions", await session.call_tool("wechat_sessions", {"limit": 4}))
            assert sessions["ok"]
            show("wechat_events", await session.call_tool("wechat_events", {"since": 0, "wait_s": 0}))
            tail = show("wechat_read_chat", await session.call_tool("wechat_read_chat", {"chat": FTS, "limit": 2}))
            assert tail["ok"] and tail["result"]["role_source"] in ("pixels", "none"), tail  # 经截图助手按像素判；截不到图时如实报 none
            client_msg_id = f"mcp-smoke-{uuid.uuid4().hex[:8]}"
            text = "🤖 desktop-operator 联调：这条由常驻服务经 MCP 接口（agent 身份）发出，没有手动点击。" + time.strftime("%Y-%m-%d %H:%M:%S")
            if send:
                first = show("wechat_send_message（真发）", await session.call_tool("wechat_send_message", {"chat": FTS, "text": text, "client_msg_id": client_msg_id}))
                assert first["result"]["state"] == "sent", first
                again = show("同一个 client_msg_id 再发", await session.call_tool("wechat_send_message", {"chat": FTS, "text": text, "client_msg_id": client_msg_id}))
                assert again["result"]["replayed"] is True, again
                tail = await session.call_tool("wechat_read_chat", {"chat": FTS, "limit": 2})
                shown = tail.structuredContent
                mine = [m for m in shown["result"]["messages"] if m.get("text") == text]
                assert len(mine) == 1 and mine[0]["role"] == "right" and mine[0]["role_source"] in ("pixels", "outbox"), shown  # 气泡里只有一条；是我们发的
                show("wechat_release", await session.call_tool("wechat_release", {}))
            refused = show("名单外的会话（不存在的名字）", await session.call_tool("wechat_send_message", {"chat": "联调用的不存在的会话", "text": "不该发出去"}))
            assert refused["ok"] is False and refused["error"]["code"] == "needs_confirmation", refused
            app = show("app_fingerprint（没在跑的应用）", await session.call_tool("app_fingerprint", {"app": "网易云音乐"}))
            print("结果：通过" if (send or app["ok"] is False) else "结果：通过（只读）")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main("--send" in sys.argv)))
