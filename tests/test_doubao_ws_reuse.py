"""豆包 TTS 连接复用契约（2026-11-11 zhp"跨句子音色不统一"根修）。

同 section（同一轮回复）的段复用一条连接串行请求——服务端会话连续性锚在
连接生命周期，一段一连接=N 个独立小会话（韵律逐请求抽卡=跨句音色漂移）。
复用失败自动回退一次性连接；kill-switch DL_DOUBAO_WS_REUSE=0。
"""
from __future__ import annotations

import pytest

from infrastructure.perception import voice_output as vo


def _audio_frame(payload: bytes) -> bytes:
    return (bytes([0x80, 0xB0, 0x10, 0x00])
            + (0).to_bytes(4, "big") + (0).to_bytes(4, "big")
            + len(payload).to_bytes(4, "big") + payload)


def _fin_frame() -> bytes:
    return (bytes([0x80, 0x80, 0x10, 0x00])
            + (152).to_bytes(4, "big") + (0).to_bytes(4, "big")
            + (0).to_bytes(4, "big"))


class _FakeWS:
    """按连接下发故障计划的假连接：每请求两帧（音频+152），recv 序号控故障。"""

    def __init__(self, state, plan: dict):
        self.plan = plan
        self.recvs = 0
        self.requests = 0
        self.closed = False
        state["conns"].append(self)

    def send_binary(self, data):
        self.requests += 1

    def recv(self):
        self.recvs += 1
        if "fail_at_recv" in self.plan and self.recvs > self.plan["fail_at_recv"]:
            raise ConnectionError("server gone")
        return _audio_frame(b"\x01\x02") if self.recvs % 2 == 1 else _fin_frame()

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _creds_and_clean(monkeypatch):
    monkeypatch.setattr(vo, "_doubao_creds", lambda iid="": ("app", "key"))
    vo._doubao_ws_cache.clear()
    yield
    vo._doubao_ws_cache.clear()


def _install(monkeypatch, plans: list[dict]):
    state: dict = {"conns": []}
    it = iter(plans)

    def make(*a, **kw):
        try:
            plan = next(it)
        except StopIteration:
            plan = {}
        return _FakeWS(state, plan)

    monkeypatch.setattr("websocket.create_connection", make)
    return state


def test_same_section_reuses_one_connection(monkeypatch):
    monkeypatch.delenv("DL_DOUBAO_WS_REUSE", raising=False)
    state = _install(monkeypatch, [{}])
    a = vo._doubao_synth("第一句", "zh_female", "+0%", section_id="sec-1")
    b = vo._doubao_synth("第二句", "zh_female", "+0%", section_id="sec-1")
    assert len(state["conns"]) == 1          # 一条连接串了两段
    assert state["conns"][0].requests == 2
    assert state["conns"][0].closed is False  # 复用连接不被关闭
    assert a and b


def test_different_section_uses_new_connection(monkeypatch):
    monkeypatch.delenv("DL_DOUBAO_WS_REUSE", raising=False)
    state = _install(monkeypatch, [{}, {}])
    vo._doubao_synth("甲回复", "zh_female", "+0%", section_id="sec-a")
    vo._doubao_synth("乙回复", "zh_female", "+0%", section_id="sec-b")
    assert len(state["conns"]) == 2


def test_reuse_failure_falls_back_to_fresh(monkeypatch):
    monkeypatch.delenv("DL_DOUBAO_WS_REUSE", raising=False)
    # 第一条连接撑过第 1 段，第 2 段首帧断（fail_at_recv=2）
    state = _install(monkeypatch, [{"fail_at_recv": 2}, {}])
    vo._doubao_synth("第一句", "zh_female", "+0%", section_id="sec-1")
    out = vo._doubao_synth("第二句", "zh_female", "+0%", section_id="sec-1")
    assert len(state["conns"]) == 2          # 复用失败 → 新建回退
    assert state["conns"][0].closed is True  # 坏连接被弃
    assert state["conns"][1].closed is False
    assert out


def test_reuse_disabled_by_env(monkeypatch):
    monkeypatch.setenv("DL_DOUBAO_WS_REUSE", "0")
    state = _install(monkeypatch, [{}, {}])
    vo._doubao_synth("第一句", "zh_female", "+0%", section_id="sec-1")
    vo._doubao_synth("第二句", "zh_female", "+0%", section_id="sec-1")
    assert len(state["conns"]) == 2          # kill-switch：退回一段一连接
    assert all(c.closed for c in state["conns"])
