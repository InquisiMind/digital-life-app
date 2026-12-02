"""发送拦截关卡三契约（2026-12-01 zhp）：对方语音转写中 → 拦下 express。

真空期问题：话还没落成事件时，未读闸（关卡一）无事件可看、preempt 无
事件可抢，模型在飞调用完成 → express 照常发 → 过时回复落库。关卡三
用会话的 asr_active（partial 流动/人声近因）堵住这个窗口：拦截但不消费
（此刻无事件可消费），等 TA 说完的投递自动唤醒后重组织。
"""
from __future__ import annotations

import types

import pytest

from domain.lifecycle.communication import check_before_send


class _FakeHub:
    def __init__(self, session):
        self._session = session


class _FakeSession:
    def __init__(self, iid: str, asr_active: bool):
        self.instance_id = iid
        self._snap = {"asr_active": asr_active}

    def latest_input_snapshot(self) -> dict:
        return self._snap


@pytest.fixture
def voice_env(monkeypatch):
    """桩掉会话获取两件套：instance id + hub。"""
    state = {"iid": "iid-g", "session": None}

    def _install(session):
        state["session"] = session

    monkeypatch.setattr(
        "infrastructure.config.get_app_instance_id", lambda: state["iid"]
    )

    class _FakeHubModule:
        pass

    import infrastructure.perception.web_voice as wv

    monkeypatch.setattr(
        wv, "get_web_voice_hub", lambda: _FakeHub(state["session"])
    )
    return _install


def test_asr_active_blocks_send(voice_env):
    voice_env(_FakeSession("iid-g", asr_active=True))
    block = check_before_send("你好", session_id="s1")
    assert block is not None
    assert block["sent"] is False
    assert "转写" in block["result_summary"]
    # 指导语义：等自动唤醒，不是 rest 计时
    assert "自动送达" in block["result_summary"]
    assert "rest" in block["result_summary"]


def test_asr_idle_allows_send(voice_env):
    voice_env(_FakeSession("iid-g", asr_active=False))
    assert check_before_send("你好", session_id="s1") is None


def test_no_voice_session_allows_send(voice_env):
    voice_env(None)
    assert check_before_send("你好", session_id="s1") is None


def test_other_instance_session_allows_send(voice_env):
    """会话属于别的实例（页面选中≠语音绑定）→ 本实例发送不受拦。"""
    voice_env(_FakeSession("iid-other", asr_active=True))
    assert check_before_send("你好", session_id="s1") is None
