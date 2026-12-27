"""timing_v2 首响打点第一批（只计时，DL_TTS_TIMING_V2 缺省关）。

钉三件事：
  1. 开关关（缺省）= 零行为变化：不造锚、payload 不带货、不打行。
  2. 开着：整链 A..K 一次记账只打一行（K 收账即摘锚），各点原始戳 + 进程内
     分段毫秒 + verdict_ms 单列。
  3. 口径：负差值原样上报不钳 0；缺失/过期点进 invalid=，绝不沿用旧锚。
"""
from __future__ import annotations

import logging
import time

import pytest

from infrastructure.perception import voice_output as vo


@pytest.fixture(autouse=True)
def _clean_timing_state(monkeypatch):
    """打点账是模块级单例：每例前后清干净，不吃别的用例的锚。"""
    monkeypatch.delenv("DL_TTS_TIMING_V2", raising=False)
    yield
    with vo._timing_mx:
        vo._timing_anchors.clear()
    vo._timing_cur_reply_ts = -1.0


def _before():
    """每例开头清（yield 前没法写两段，拆个函数复用）。"""
    with vo._timing_mx:
        vo._timing_anchors.clear()
    vo._timing_cur_reply_ts = -1.0


def _stamp() -> dict:
    return {"mono": time.monotonic(), "wall": time.time()}


def _anchor(**over) -> dict:
    a = {"turn_id": "w1", "reply_id": 555000, "t": {}, "verdict_ms": None,
         "born_wall": time.time()}
    a.update(over)
    return a


# ── 1. 开关关 = 零行为变化 ────────────────────────────────────────────────────

def test_off_by_default_every_helper_is_noop():
    _before()
    assert vo._timing_v2_enabled() is False
    assert vo._timing_new_reply_anchor(123.0) is None
    assert vo.timing_v2_master_recv({"timing_v2": {"reply_id": 1}}) is None
    a = _anchor()
    vo._timing_register_seq(1, a)          # 关着不挂账
    with vo._timing_mx:
        assert vo._timing_anchors == {}
    vo._timing_mark(1, "E")
    assert "E" not in a["t"]


def test_off_submit_payload_carries_no_timing_key(monkeypatch):
    _before()
    seen = {}

    class _R:
        status_code = 200

        def json(self):
            return {"ok": True}

    def fake_post(url, json=None, timeout=None):
        seen.update(json or {})
        return _R()

    monkeypatch.setattr("httpx.post", fake_post)
    assert vo._speak_via_master("hi", "doubao:x", "+0%", "iid0123456789") is True
    assert "timing_v2" not in seen          # 关着不带过河字段


# ── 2. 开着：锚生命周期 + 一行账 ─────────────────────────────────────────────

def test_anchor_first_sentence_once_per_reply(monkeypatch):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    monkeypatch.setattr(
        "domain.lifecycle.runtime_context.get_current_wake_id", lambda: "wake-77")
    a1 = vo._timing_new_reply_anchor(100.0)
    assert a1 is not None and a1["turn_id"] == "wake-77"
    assert a1["reply_id"] == 100000 and "A" in a1["t"]
    assert vo._timing_new_reply_anchor(100.0) is None    # 同回复第 2 句不补账
    assert vo._timing_new_reply_anchor(0.0) is None      # 未 armed 不进账
    a3 = vo._timing_new_reply_anchor(100.5)
    assert a3 is not None and a3 is not a1               # 新回复新锚


def test_submit_marks_c_and_carries_anchor(monkeypatch):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    anchor = vo._timing_new_reply_anchor(200.0)
    seen = {}

    class _R:
        status_code = 200

        def json(self):
            return {"ok": True}

    monkeypatch.setattr("httpx.post",
                        lambda url, json=None, timeout=None: seen.update(json or {}) or _R())
    assert vo._speak_via_master("x", "doubao:x", "+0%", "iid0123456789",
                                _timing=anchor) is True
    assert "C" in seen["timing_v2"]["t"]
    assert "A" in seen["timing_v2"]["t"] and "B" not in seen["timing_v2"]["t"]


def test_recv_rejects_garbage(monkeypatch):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    assert vo.timing_v2_master_recv({}) is None
    assert vo.timing_v2_master_recv({"timing_v2": "junk"}) is None
    assert vo.timing_v2_master_recv({"timing_v2": {"reply_id": "x"}}) is None
    seed = vo.timing_v2_master_recv({"timing_v2": {
        "turn_id": "w1", "reply_id": 555000, "verdict_ms": 7,
        "t": {"A": _stamp(), "B": _stamp(), "C": _stamp()},
        "junk_field": "ignored"}})
    assert seed is not None and "D" in seed["t"]
    assert {"A", "B", "C"} <= set(seed["t"]) and seed["verdict_ms"] == 7


def test_master_chain_emits_exactly_one_line(monkeypatch, caplog):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    seq = 900001
    seed = vo.timing_v2_master_recv({"timing_v2": {
        "turn_id": "w1", "reply_id": 555000, "verdict_ms": 7,
        "t": {"A": _stamp(), "B": _stamp(), "C": _stamp()}}})
    vo._timing_register_seq(seq, seed)

    def fake_doubao(text, spk, rate, timeout=20, instance_id="", on_chunk=None,
                    timing_seq=-1):
        vo._timing_mark(timing_seq, "H")   # 与真函数同款：请求前记 H
        if on_chunk:
            on_chunk(b"\x00\x01" * 100)
        return b"wav"

    monkeypatch.setattr(vo, "_doubao_synth_v3", fake_doubao)

    class _Port:
        def push_tts_stream_start(self, *a, **k):
            return "ok"

        def push_tts_stream_data(self, *a, **k):
            return True

    monkeypatch.setattr(vo, "playback_port", lambda: _Port())
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        vo._timing_mark(seq, "E")   # speak() 入队时记 E；本例直接调合成项，补上这一步
        vo._synthesize_item((seq, "你好呀", "doubao:zh_female_vv_uranus_bigtts",
                             "+0%", "abcdefgh", 555.0, ""))
        with vo._send_outbox_lock:
            q = vo._send_outbox[seq]
            first_item = q.popleft()          # _SEND_FIRST：发送线程唯一的出门路
        vo._send_one_item(seq, first_item)

    lines = [r.getMessage() for r in caplog.records if "timing_v2 " in r.getMessage()
             and r.getMessage().startswith("timing_v2")]
    assert len(lines) == 1
    line = lines[0]
    for p in "ABCDEFGHIJK":
        assert f" {p}=" in line
    assert "turn_id=w1" in line and "reply_id=555000" in line
    assert f"seq={seq}" in line and "first_chunk=1" in line
    assert "verdict_ms=7" in line and "invalid=" not in line
    with vo._timing_mx:
        assert seq not in vo._timing_anchors   # K 收账即摘
    with vo._send_outbox_lock:                 # 清场：不留残账给别的用例
        vo._send_inflight.discard(seq)
        vo._send_outbox.pop(seq, None)
        vo._send_stream_state.pop(seq, None)


# ── 3. 口径：负差值原样 / 缺失点 invalid / 过期不沿用 ─────────────────────────

def test_negative_delta_reported_raw_not_clamped(monkeypatch, caplog):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    a = vo._timing_stamp()
    anchor = _anchor(t={"A": a, "B": {"mono": a["mono"] - 0.05, "wall": 0.0}})
    vo._timing_register_seq(900002, anchor)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        vo._timing_finish(900002)
    line = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("timing_v2")][-1]
    assert "ab_ms=-" in line                  # 原样上报负值，绝不钳 0
    assert "invalid=C,D,E,F,G,H,I,J,K" in line   # 缺失点如实列


def test_expired_anchor_stops_collecting_and_gets_purged(monkeypatch):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    anchor = _anchor(born_wall=time.time() - 200.0)
    vo._timing_register_seq(900003, anchor)
    vo._timing_mark(900003, "E")
    assert "E" not in anchor["t"] and anchor.get("expired") is True
    vo._timing_register_seq(900004, _anchor())   # 下一次挂账顺带清过期
    with vo._timing_mx:
        assert 900003 not in vo._timing_anchors and 900004 in vo._timing_anchors


def test_missing_anchor_mark_is_silent(monkeypatch, caplog):
    _before()
    monkeypatch.setenv("DL_TTS_TIMING_V2", "1")
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        vo._timing_mark(999999, "F")          # 无锚 seq：跳过不炸
        vo._timing_finish(999999)             # 无锚收账：静默
    assert not [r for r in caplog.records if r.getMessage().startswith("timing_v2")]
