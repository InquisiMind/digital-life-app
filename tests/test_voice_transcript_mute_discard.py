"""转写队列·静音丢弃水位（2026-12-14 施工单一，zhp 拍板：静音时在途半句直接丢弃）。

事实（线上判案）：点静音后仍投出三条碎片（+1.2s/+6s/+18s）——音频全部是
静音前已上行的（字节账 sent=0 铁证），云端按自己的断句节奏晚到滴漏，且走
快道抢占。规则：静音时刻的流末端字节=丢弃水位——在途立即清掉不投；窗口内
bg ≤ 水位的迟到定稿/草稿丢（静音前区间）；bg > 水位=静音后新话照常走且
摘除水位（宁可漏丢不可错丢）；窗口过期/无区间路径（bg=None）退化现状。
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from infrastructure.perception.voice import transcript as tmod
from infrastructure.perception.voice.transcript import UtteranceBuffer

S1, E1 = 8949184, 9605504            # 静音前在途句（partial 起点 S1）
GAP_BG = S1 - 2176                   # 更早的未见过区间（重叠对账盖不住，只有水位能接住）
NEW_BG, NEW_ED = 9961664, 10240000   # 静音后的新话（上行字节只增不回退）


def _synth(n: int, base: int = 0x4E00) -> str:
    """n 个互不相同的汉字（合成文本，片段内不自重复）。"""
    return "".join(chr(base + i) for i in range(n))


class _FakeTime:
    """可拨的时间（窗口过期测试用；只替换 transcript 模块内引用）。"""
    t = 1000.0

    @staticmethod
    def time():
        return _FakeTime.t


@pytest.fixture
def fake_time(monkeypatch):
    _FakeTime.t = 1000.0
    monkeypatch.setattr(tmod, "time", _FakeTime)
    return _FakeTime


# ── 账本水位 ─────────────────────────────────────────────────────────────

def test_mute_discard_clears_inflight():
    """静音瞬间：在途草稿+已定稿未投立即清掉，不投递。"""
    buf = UtteranceBuffer()
    buf.feed_partial(_synth(30), bg=S1)                    # 在途草稿
    buf.feed_sentence(_synth(20, 0x6000), bg=S1, ed=E1)    # 同区间定稿（改写确认入队）
    n = buf.arm_mute_discard(window_s=20)
    assert n == 1                                          # 队里在途的只有这一条
    assert buf.consume(force=True) == ""                   # 清而不投
    assert buf.stats()["pending"] == 0


def test_mute_discard_late_fragments_dropped(fake_time):
    """窗口内迟到的静音前区间：重叠对账盖不住的（没见过的更早区间）由水位接住。"""
    buf = UtteranceBuffer()
    buf.feed_partial(_synth(30), bg=S1)
    buf.arm_mute_discard(window_s=20)
    # 云端把这条句改判为更早的区间（草稿没见过起点 GAP_BG）——已投滚动账
    # 无该区间、重叠判不上，水位判 bg ≤ 静音点 → 丢。
    buf.feed_sentence(_synth(40, 0x7000), bg=GAP_BG, ed=S1)
    buf.feed_partial(_synth(8, 0x8000), bg=S1)             # 同句续流残片
    assert buf.consume(force=True) == ""
    assert buf.stats()["pending"] == 0


def test_mute_discard_new_speech_passes(fake_time):
    """静音后新话（bg > 水位）照常入队可投，且顺手摘除水位。"""
    buf = UtteranceBuffer()
    buf.feed_partial(_synth(30), bg=S1)
    buf.arm_mute_discard(window_s=3600)
    new = _synth(25, 0x9000)
    buf.feed_sentence(new, bg=NEW_BG, ed=NEW_ED)
    assert buf.consume(force=True) == new                  # 新话正常投出
    # 水位已摘：此后即使 bg ≤ 旧水位也不再丢（退化现状——宁可漏丢不可错丢）
    buf.feed_sentence(_synth(10, 0xA000), bg=GAP_BG, ed=S1)
    assert buf.stats()["pending"] == 1


def test_mute_discard_window_expiry_falls_open(fake_time):
    """窗口过期：静音前区间的迟到碎片不再丢（退化现状投出）。"""
    buf = UtteranceBuffer()
    buf.feed_partial(_synth(30), bg=S1)
    buf.arm_mute_discard(window_s=20)
    fake_time.t = 1021.0                                   # 拨过窗口（arm 在 t=1000）
    late = _synth(15, 0xB000)
    buf.feed_sentence(late, bg=GAP_BG, ed=S1)
    assert buf.consume(force=True) == late                 # 现状行为：照常投出


def test_mute_discard_no_interval_path_fails_open():
    """无区间路径（bg=None，本地/交棒）：水位管不着，一切照旧。"""
    buf = UtteranceBuffer()
    buf.feed_partial(_synth(30), bg=None)
    buf.arm_mute_discard(window_s=20)
    text = _synth(20, 0xC000)
    buf.feed_sentence(text, bg=None, ed=None)
    assert buf.consume(force=True) == text


# ── 会话方法（web_voice）与跨进程分发 ────────────────────────────────────

def _stub_session():
    """只挂 discard_inflight_for_mute 的最小桩（真会话构造太重；该方法只用
    self._buf 与日志）。"""
    from infrastructure.perception.web_voice import WebVoiceSession

    class _Stub:
        instance_id = "iid-x"

        def __init__(self):
            self._buf = UtteranceBuffer()

    _Stub.discard_inflight_for_mute = WebVoiceSession.discard_inflight_for_mute
    return _Stub()


def test_session_mute_discard_default_on(monkeypatch):
    """缺省开：调用即清在途（信号丢了才有「ASR 停吐」兜底退化现状）。"""
    monkeypatch.delenv("ASR_MUTE_DISCARD", raising=False)
    monkeypatch.delenv("ASR_MUTE_DISCARD_WINDOW_S", raising=False)
    s = _stub_session()
    s._buf.feed_partial(_synth(30), bg=S1)
    out = s.discard_inflight_for_mute()
    assert out["ok"] is True and not out.get("skipped")
    assert s._buf.consume(force=True) == ""


def test_session_mute_discard_env_off(monkeypatch):
    """ASR_MUTE_DISCARD=off：整体关断，在途保留（回退=现状）。"""
    monkeypatch.setenv("ASR_MUTE_DISCARD", "off")
    s = _stub_session()
    s._buf.feed_partial(_synth(30), bg=S1)
    assert s.discard_inflight_for_mute() == {"ok": True, "skipped": True}
    assert s._buf.pending_preview() != ""                  # 现状保留（未清）


def test_route_dispatch_discard_inflight(monkeypatch):
    """session_control 分发：discard_inflight → 会话方法，回包=其返回事实。"""
    from application.api.voice_ws_routes import _handle_voice_session_control

    calls = []

    class _S:
        instance_id = "iid-x"

        def discard_inflight_for_mute(self):
            calls.append(1)
            return {"ok": True, "cleared": 2}

    class _Req:
        def __init__(self, body):
            self._b = body

        async def json(self):
            return self._b

    monkeypatch.setattr(
        "infrastructure.perception.web_voice.get_web_voice_hub",
        lambda: SimpleNamespace(_session=_S()))
    resp = asyncio.run(_handle_voice_session_control(_Req(
        {"instance": "iid-x", "action": "discard_inflight", "params": {}})))
    assert json.loads(resp.text) == {"ok": True, "cleared": 2}
    assert calls == [1]
