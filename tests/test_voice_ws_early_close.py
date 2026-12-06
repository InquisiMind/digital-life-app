"""语音 WS 孤儿会话契约（2026-11-08 秒死排障连带发现）。

事故：客户端在 start_session 的线程化窗口（asyncio.to_thread，0.2~3s）内
先断开 → 服务端 hello send_json 撞 closing transport 抛异常 → 异常点在
try/finally 之前 → stop_session 永不执行 → hub 会话孤儿占坑，直到被
下一条连接逐旧。修复把 hello 收进 try 后，任何失败都必须走 finally 清理。

本契约用真实 aiohttp 服务器 + 真 TCP 锁死（仓库无 pytest-asyncio 依赖，
asyncio.run 单循环内起服务器+客户端，不引入新包）：
  1. 连接即断 → stop_session 必被调（孤儿根治）
  2. 正常会话 → hello 必达、stop TEXT 必收尾
  3. _log_dropped_push 吞推送异常不外抛
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

import aiohttp
import pytest
from aiohttp import web

from application.api import voice_ws_routes


class _FakeHub:
    """start_session 可注入延迟（复现线程化窗口），stop 记账供断言。"""

    def __init__(self, start_delay: float = 0.0) -> None:
        self.start_delay = start_delay
        self.started: list[str] = []
        self.stopped_tokens: list[int] = []
        self.channels: list[str] = []      # 路由层解析后传入的通道（B2）
        self._session = None  # 路由做 `hub._session and ...`，None=跳过 set_binary_push

    def start_session(self, instance_id: str, push: Any, silent_intent: str | None = None, customer: str = "", customer_name: str = "", channel: str = "") -> tuple[bool, str, int]:
        if self.start_delay:
            time.sleep(self.start_delay)
        self.started.append(instance_id)
        self.channels.append(channel)
        return True, "", 42

    def stop_session(self, token: int) -> dict[str, Any]:
        self.stopped_tokens.append(token)
        return {"instance_id": "iiiiiiii", "seconds": 0.1, "ok": True}


@pytest.fixture
def fake_hub(monkeypatch):
    """路由在 handler 内部 `from ... import get_web_voice_hub`——函数内 import
    每次调用时解析，monkeypatch 模块属性即可命中补丁版。"""
    import infrastructure.perception.web_voice as wv

    hub = _FakeHub()
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: hub)
    return hub


async def _run_scenario(hub: _FakeHub, client: Callable[[int], Any]) -> None:
    """单循环内起真实服务器 → 跑客户端场景 → 清理（真实 TCP 路径）。"""
    app = web.Application()
    app.router.add_get("/internal/voice/ws", voice_ws_routes._handle_voice_ws)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        await client(port)
    finally:
        await runner.cleanup()


async def _wait_stopped(hub: _FakeHub, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not hub.stopped_tokens:
        await asyncio.sleep(0.05)


def test_early_close_still_calls_stop_session(fake_hub):
    """连接即断（早于 start_session 完成）→ stop_session 必被调（孤儿根治）。"""
    hub = fake_hub
    hub.start_delay = 0.3  # 客户端在这个窗口内先走

    async def client(port: int) -> None:
        async with aiohttp.ClientSession() as s:
            ws = await s.ws_connect(
                f"http://127.0.0.1:{port}/internal/voice/ws?instance=iiiiiiii"
            )
            # 立即硬断：不给服务端任何读机会（模拟壳崩溃/进程死亡）
            await ws.close()
        await _wait_stopped(hub)
        assert hub.started == ["iiiiiiii"]
        assert hub.stopped_tokens == [42], "客户端早关后必须走 finally 清理会话"

    asyncio.run(_run_scenario(hub, client))


def test_normal_flow_hello_then_stop(fake_hub):
    """正常路径：hello 必达、stop TEXT 收尾、stop_session 带对账 token。"""
    hub = fake_hub

    async def client(port: int) -> None:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(
                f"http://127.0.0.1:{port}/internal/voice/ws?instance=iiiiiiii"
            ) as ws:
                hello = await ws.receive()
                assert hello.type == aiohttp.WSMsgType.TEXT
                assert '"hello"' in hello.data
                await ws.send_json({"type": "stop"})
                # 服务端 break → finally → stop_session → ws.close()
                await ws.close()
        await _wait_stopped(hub)
        assert hub.started == ["iiiiiiii"]
        assert hub.stopped_tokens == [42]
        # 通道由路由层解析后传给会话（2026-12-06 语音栈重构 B2）：会话拿到的
        # 就是路由对同一实例的解析结果，且是个字符串
        assert hub.channels == [voice_ws_routes._voice_channel_for("iiiiiiii", "")]
        assert isinstance(hub.channels[0], str)

    asyncio.run(_run_scenario(hub, client))


def test_customer_handshake_skips_channel_resolution(fake_hub, monkeypatch):
    """客户会话自带通道（customer:<cid>）：路由不解析，传给会话的是空串。"""
    from domain.lifecycle import conversation_log

    def _must_not_resolve(iid: str) -> str:
        raise AssertionError("客户会话不应触达通道解析")

    monkeypatch.setattr(conversation_log, "resolve_bound_voice_channel", _must_not_resolve)
    hub = fake_hub

    async def client(port: int) -> None:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(
                f"http://127.0.0.1:{port}/internal/voice/ws?instance=svc-demo&customer=c1"
            ) as ws:
                hello = await ws.receive()
                assert hello.type == aiohttp.WSMsgType.TEXT and '"hello"' in hello.data
                await ws.close()
        await _wait_stopped(hub)
        assert hub.started == ["svc-demo"]
        assert hub.channels == [""], "客户会话的通道由会话按 customer 自己拼，路由不解析"

    asyncio.run(_run_scenario(hub, client))


def test_playback_reports_reach_the_session_through_one_entry(fake_hub, tmp_path, monkeypatch):
    """壳上报播放起止 → 路由只转给会话的 note_browser_playback，自己不判
    「模型开口」（2026-12-07 收敛：此前路由在每次起播/播完时另调
    note_agent_voice_started——静默期间，小满自己回复的尾巴起播即被顶出
    静默；口径归会话，见 test_voice_gates_adapter）。"""
    from infrastructure.perception import voice_output as vo

    monkeypatch.setattr(vo, "_tts_marker_path_for", lambda iid: tmp_path / f"tts_active_{iid}")

    class _Session:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def set_binary_push(self, push: Callable[[bytes], None]) -> None:
            self.calls.append(("set_binary_push",))

        def note_browser_playback(self, started: bool) -> None:
            self.calls.append(("playback", started))

    hub = fake_hub
    session = _Session()
    hub._session = session

    async def client(port: int) -> None:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(
                f"http://127.0.0.1:{port}/internal/voice/ws?instance=iiiiiiii"
            ) as ws:
                hello = await ws.receive()
                assert hello.type == aiohttp.WSMsgType.TEXT and '"hello"' in hello.data
                await ws.send_json({"type": "tts_playback", "state": "start"})
                await ws.send_json({"type": "tts_playback", "state": "end"})
                await ws.send_json({"type": "stop"})
        await _wait_stopped(hub)
        assert session.calls == [
            ("set_binary_push",), ("playback", True), ("playback", False)]

    asyncio.run(_run_scenario(hub, client))


def test_log_dropped_push_swallows():
    """推送异常回收器：失败 future 不外抛（Task exception 噪音根治）。"""

    class _Boom:
        def cancelled(self) -> bool:
            return False

        def exception(self) -> Exception:
            return RuntimeError("Cannot write to closing transport")

    voice_ws_routes._log_dropped_push(_Boom())  # 不抛即过

    class _Cancelled:
        def cancelled(self) -> bool:
            return True

        def exception(self) -> Exception:
            raise AssertionError("cancelled future 不应被取 exception")

    voice_ws_routes._log_dropped_push(_Cancelled())
