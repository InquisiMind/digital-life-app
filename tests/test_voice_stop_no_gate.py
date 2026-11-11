"""打断无实例门契约（2026-11-09 zhp"右上角打断只停一句/根本不停"根修）。

事故：session_control 的 stop_playback 挂在实例匹配门后面——"切实例不动
语音"设计下页面选中实例≠语音绑定实例是常态，点喇叭全部 no_session 静默
拒掉（实证 14:39:20 连点 4 次全 200，stop 从未执行，播报继续）。

打断语义="让正在响的声音停下"，对象是活跃语音会话本身，不是页面选中
的实例。契约三条：
  1. body.instance≠绑定实例 → stop 仍执行，target=绑定实例（优先真身）
  2. 无活跃会话 → 走 body.instance 兜底，不 500
  3. 其他 action 的实例门保持原样（只对 stop 放行）
"""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from application.api import voice_ws_routes


class _FakeSession:
    def __init__(self, instance_id: str) -> None:
        self.instance_id = instance_id


class _FakeHub:
    def __init__(self, session: _FakeSession | None) -> None:
        self._session = session
        self.stop_web_calls: list[str] = []

    def stop_web_tts(self, instance_id: str = "") -> bool:
        self.stop_web_calls.append(instance_id)
        return self._session is not None


def _make_hub(monkeypatch, session: _FakeSession | None):
    """patch get_web_voice_hub 与 voice_output.stop_playback（路由函数内
    lazy import → 都打在源模块命名空间）。返回 (hub, 本地停播记账)。"""
    import infrastructure.perception.web_voice as wv
    import infrastructure.perception.voice_output as vo

    hub = _FakeHub(session)
    calls: list[str] = []
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: hub)
    monkeypatch.setattr(vo, "stop_playback",
                        lambda grace_seconds=2.0, instance_id="": calls.append(instance_id) or True)
    return hub, calls


async def _post_once(body: dict[str, Any]) -> dict[str, Any]:
    """单循环内起真实服务器 → 发一次 POST → 清理（真 TCP 路径）。"""
    app = web.Application()
    app.router.add_post("/internal/voice/session_control",
                        voice_ws_routes._handle_voice_session_control)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{port}/internal/voice/session_control",
                              json=body) as r:
                assert r.status == 200, await r.text()
                return await r.json()
    finally:
        await runner.cleanup()


def test_stop_cross_instance_uses_bound_instance(monkeypatch):
    """页面选中 A、语音绑 B → stop 打到 B（绑定实例优先），不打错桶。"""
    hub, calls = _make_hub(monkeypatch, _FakeSession("iiii-bound-B"))
    d = asyncio.run(_post_once({"instance": "iiii-page-A", "action": "stop_playback"}))
    assert d["ok"] is True
    assert d["bound_instance"] == "iiii-bound-B"
    assert d["web"] is True
    assert hub.stop_web_calls == ["iiii-bound-B"]   # 不是页面选中的 A
    assert calls == ["iiii-bound-B"]                # 纪元桶落会话真身


def test_stop_without_session_falls_back_to_body_iid(monkeypatch):
    """无活跃会话 → body.instance 兜底，web=False 也不 500。"""
    _, calls = _make_hub(monkeypatch, None)
    d = asyncio.run(_post_once({"instance": "iiii-page-A", "action": "stop_playback"}))
    assert d["ok"] is True
    assert d["bound_instance"] == ""
    assert d["web"] is False
    assert calls == ["iiii-page-A"]


def test_other_actions_keep_instance_gate(monkeypatch):
    """门只对 stop 放行：其余 action 的 no_session 语义不变。"""
    _make_hub(monkeypatch, _FakeSession("iiii-bound-B"))
    d = asyncio.run(_post_once({"instance": "iiii-page-A", "action": "get_silent_log"}))
    assert d["ok"] is False
    assert d.get("code") == "no_session"
