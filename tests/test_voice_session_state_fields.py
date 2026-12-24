"""GET /internal/voice/session_state 的收音态字段（2026-12-23 zhp「假的对话状态」）。

页面刷新/重开窗口后重新接上一个没断的语音会话时，壳对「已在会话中」直接回成功、引擎也
不再发 silent_enter/hello——页面只能从这个接口问「此刻在不在待机」，所以除了 active 还要
带回 silent / persist。只读：不许走会话自己的 `_in_silent()`（会把到期的静默期顺手关掉
并推一条 silent_exit，GET 不该有副作用）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import make_mocked_request

from application.api import voice_ws_routes as routes

INF = float("inf")
NOW = 1_000.0


class _Session:
    """会话桩：只有这个接口读的三个东西。`_in_silent` 一被调用就炸——只读接口不该碰它。"""

    def __init__(self, instance_id: str = "i1", until: float = 0.0, persist: bool = False) -> None:
        self.instance_id = instance_id
        self._silent_until = until
        self._silent_persist = persist

    def _in_silent(self) -> bool:
        raise AssertionError("只读接口走了会话的 _in_silent()（会关掉到期的静默期并推 silent_exit）")


async def _get(monkeypatch, session: object, instance: str = "i1") -> dict:
    hub = types.SimpleNamespace(_session=session)
    monkeypatch.setitem(sys.modules, "infrastructure.perception.web_voice",
                        types.SimpleNamespace(get_web_voice_hub=lambda: hub))
    path = "/internal/voice/session_state" + (f"?{urlencode({'instance': instance})}" if instance else "")
    resp = await routes._handle_voice_session_state(make_mocked_request("GET", path))
    return json.loads(resp.body)


@pytest.mark.parametrize(("until", "persist", "want"), [
    (INF, True, (True, True)),    # 待机：无限期 + persist
    (INF, False, (True, False)),  # 聆听：无限期、不 persist
    (NOW + 30, False, (True, False)),   # 有限时长：没到期
    (NOW - 1, True, (False, False)),    # 到期了=不在静默期
    (0.0, True, (False, False)),        # 对话
])
def test_silent_state_now_reads_the_three_modes_and_expiry(until, persist, want):
    assert routes._silent_state_now(_Session(until=until, persist=persist), NOW) == want


def test_silent_state_now_tolerates_a_session_without_the_fields():
    assert routes._silent_state_now(object(), NOW) == (False, False)


def test_silent_state_now_defaults_to_the_wall_clock():
    assert routes._silent_state_now(_Session(until=INF, persist=True)) == (True, True)


@pytest.mark.parametrize(("session", "instance", "want"), [
    (_Session("i1", INF, True), "i1", (True, True, True)),
    (_Session("i1", INF, False), "i1", (True, True, False)),
    (_Session("i1", 0.0, False), "i1", (True, False, False)),
    (_Session("i2", INF, True), "i1", (False, False, False)),   # 会话是别的实例的
    (None, "i1", (False, False, False)),
])
def test_session_state_reports_active_and_listening_mode(monkeypatch, session, instance, want):
    body = asyncio.run(_get(monkeypatch, session, instance))
    assert body["ok"] is True
    assert (body["active"], body["silent"], body["persist"]) == want


def test_session_state_leaves_an_expired_period_alone(monkeypatch):
    """到期的静默期按时间算成「不在」，但不改会话、不替它做到期收尾。"""
    s = _Session("i1", INF, True)
    s._silent_until = 1.0
    body = asyncio.run(_get(monkeypatch, s, "i1"))
    assert (body["active"], body["silent"], body["persist"]) == (True, False, False)
    assert s._silent_until == 1.0
