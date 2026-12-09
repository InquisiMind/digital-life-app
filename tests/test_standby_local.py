"""值守本地闸测试（2026-12-09 zhp 拍板切流：值守期人声不上云）。

链路：VAD 过门帧 → StandbySegmenter 攒段（静音 1.2s 收口）→ 本地
SenseVoice 转写 → wake_hit_in_text 唤醒判定 → 命中=段塞 preroll+复用
懒开流升级云流重转写；未命中=日志（背景收集 v1 挂账）。播报期弃权
（TTS 自食防线）。模型缺失/开关关自动回退现行为。
"""
from __future__ import annotations

import threading

import numpy as np
import pytest


# ── StandbySegmenter 纯逻辑 ───────────────────────────────────────────────

def _seg():
    from infrastructure.perception.audio_sense.standby import StandbySegmenter
    return StandbySegmenter()


def test_segmenter_accumulates_and_closes_on_quiet():
    s = _seg()
    assert s.absorb(b"\x01" * 3200, True, 0.0) is None
    assert s.absorb(b"\x02" * 3200, True, 0.5) is None     # 段内（未满部分节拍）
    assert s.absorb(b"\x00" * 320, False, 0.8) is None     # 词间短静音
    out = s.absorb(b"\x00" * 320, False, 2.5)
    assert out == ("final", b"\x01" * 3200 + b"\x02" * 3200)
    assert s.buf == bytearray()


def test_segmenter_new_utterance_after_long_quiet_closes_prev():
    s = _seg()
    s.absorb(b"\x01" * 4000, True, 0.0)
    s.absorb(b"\x02" * 4000, True, 5.0)   # 距上次 5s：先收上一段再开新段
    assert s.buf == bytearray(b"\x02" * 4000)


def test_segmenter_partial_fires_mid_utterance():
    """边说边判：段内攒满 0.5s 出部分段，之后每 0.8s 新音频再出。"""
    s = _seg()
    assert s.absorb(b"\x01" * 8000, True, 0.0) is None          # 0.25s 未达起判线
    out = s.absorb(b"\x01" * 10000, True, 0.3)                  # 攒到 0.56s
    assert out == ("partial", b"\x01" * 18000)
    assert s.absorb(b"\x01" * 1000, True, 0.4) is None          # 节拍未满不再出
    out = s.absorb(b"\x01" * 25600, True, 1.0)                  # 新音频满 0.8s
    assert out == ("partial", b"\x01" * 44600)
    assert s._partial_mark == 44600


def test_segmenter_reset_clears_partial_state():
    s = _seg()
    s.absorb(b"\x01" * 20000, True, 0.0)
    s.reset()
    assert not s.buf and s._partial_mark == 0 and s.last_speech is None


def test_segmenter_min_bytes_discard():
    s = _seg()
    s.absorb(b"\x01" * 100, True, 0.0)          # 100B 噪点
    assert s.absorb(b"\x00" * 16, False, 3.0) is None   # 空收口=噪点弃，不上抛
    assert s.flush() == b""


def test_segmenter_flush_forces_close():
    s = _seg()
    s.absorb(b"\x01" * 5000, True, 0.0)
    assert s.flush() == b"\x01" * 5000
    assert s.flush() == b""


def test_standby_local_enabled_env(monkeypatch):
    from infrastructure.perception.audio_sense import standby
    monkeypatch.delenv("DIGITAL_LIFE_STANDBY_LOCAL", raising=False)
    assert standby.standby_local_enabled() is True    # 缺省开（zhp 拍板）
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_LOCAL", "0")
    assert standby.standby_local_enabled() is False


# ── 会话接线（__new__ 最小态） ────────────────────────────────────────────

class _FakeASR:
    def __init__(self, text: str):
        self.text = text
        self.calls = []

    def transcribe(self, pcm, sr):
        self.calls.append(pcm)
        return self.text


def _session(fake_asr=None, silent=True):
    """最小会话态：只装 _wake_gate_permits/_standby_local_* 路径所需属性。

    floor_active 是 property 不直接赋——需要 True 的测试用 monkeypatch
    打类级 property（见 test_gate_playback_abstains）；未打桩时
    _standby_local_gate 里 getattr(self, "floor_active", False) 走缺省。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    from infrastructure.perception.audio_sense.standby import StandbySegmenter

    s = WebVoiceSession.__new__(WebVoiceSession)
    s._stream = None
    s._stream_creating = False
    s._standby_upgrading = False
    s._standby_local_asr = fake_asr if fake_asr is not None else _FakeASR("")
    s._standby_seg = StandbySegmenter()
    s._preroll = bytearray()   # 与生产同型（feed/extend 语义一致）
    s._stream_lock = threading.Lock()
    s._silent_keywords = ["小满"]
    s._silent_buf = []
    s._in_silent = lambda: silent
    s.gate_opened_calls = []
    s._gate_opened = lambda: s.gate_opened_calls.append(1)
    return s


def test_gate_silent_absorbs_and_never_permits_cloud():
    s = _session()
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 3200          # 进段
    assert s._wake_gate_permits(b"\x02" * 3200, True) is False
    assert len(s._standby_seg.buf) == 6400


def test_gate_playback_abstains(monkeypatch):
    from infrastructure.perception.web_voice import WebVoiceSession
    monkeypatch.setattr(WebVoiceSession, "floor_active",
                        property(lambda self: True))
    s = _session()
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 0             # 播报期不进段


def test_gate_upgrading_returns_true_without_absorb():
    s = _session()
    s._standby_upgrading = True
    assert s._wake_gate_permits(b"\x01" * 3200, True) is True
    assert len(s._standby_seg.buf) == 0


def test_gate_not_silent_falls_through():
    """非值守：不走本地闸（不进段）——原判定链不受影响。"""
    s = _session(silent=False)
    # 非 silent 下 active 分支短路；此处不 RMS 门全链，只验不进段
    s._standby_local_gate = lambda *a: (_ for _ in ()).throw(
        AssertionError("should not be called"))
    try:
        s._wake_gate_permits(b"\x01" * 3200, True)
    except AttributeError:
        pass   # 落到原 RMS 门缺属性即止——重点是没进本地闸


def test_judge_hit_upgrades_via_preroll(monkeypatch):
    s = _session(fake_asr=_FakeASR("小马帮我看看日程"))
    monkeypatch.setattr("infrastructure.perception.voice.stream.preroll_cap",
                        lambda **k: 100000)
    s._standby_local_judge(b"\x01" * 8000, False)
    assert bytes(s._preroll) == b"\x01" * 8000      # 段塞进预滚
    assert s.gate_opened_calls == [1]               # 复用懒开流升级
    assert s._standby_upgrading is False            # 升级态已清


def test_judge_homophone_hit_upgrades(monkeypatch):
    s = _session(fake_asr=_FakeASR("喂，小妈，你在吗"))
    monkeypatch.setattr("infrastructure.perception.voice.stream.preroll_cap",
                        lambda **k: 100000)
    s._standby_local_judge(b"\x01" * 8000, False)
    assert s.gate_opened_calls == [1]               # 同音网（小妈→小满）


def test_judge_miss_no_upgrade():
    s = _session(fake_asr=_FakeASR("今天天气真不错"))
    s._standby_local_judge(b"\x01" * 8000, False)
    assert not s._preroll and s.gate_opened_calls == []


def test_judge_no_double_upgrade(monkeypatch):
    """并发裁判闸：升级中（另一线程已置位）不再重复塞段/开流。"""
    s = _session(fake_asr=_FakeASR("小满在吗"))
    monkeypatch.setattr("infrastructure.perception.voice.stream.preroll_cap",
                        lambda **k: 100000)
    s._standby_upgrading = True                     # 别的线程已在升级
    s._standby_local_judge(b"\x01" * 8000, False)
    assert not s._preroll and s.gate_opened_calls == []


def test_active_false_without_model(monkeypatch, tmp_path):
    """模型缺失降级：active=False，门回到原链路（云流照开）。"""
    import infrastructure.perception.local_speech as ls
    s = _session()
    s._standby_local_asr = None                     # 触发懒构建
    monkeypatch.setattr(ls, "LocalSenseVoiceASR",
                        lambda: (_ for _ in ()).throw(RuntimeError("no model")))
    assert s._standby_local_active() is False
    assert s._standby_local_asr is False            # 探明不可用，防每帧重探


def test_judge_budget_blocked_alerts_not_upgrades(monkeypatch):
    """升级预检：日预算耗尽→告警中心留账+不升级（喊了不理必须告出）。"""
    s = _session(fake_asr=_FakeASR("小满在吗"))
    monkeypatch.setattr("infrastructure.perception.voice.stream.preroll_cap",
                        lambda **k: 100000)
    s._asr_budget_exceeded = lambda: True
    alerts = []
    import infrastructure.observability.alerts as al
    monkeypatch.setattr(al, "report_alert",
                        lambda kind, msg, instance_id=None: alerts.append(kind))
    s._standby_local_judge(b"\x01" * 8000, False)
    assert alerts == ["standby_upgrade_blocked"]
    assert not s._preroll and s.gate_opened_calls == []


def test_judge_miss_final_collects_background_note():
    """收口未命中→进 _silent_buf（值守背景收集，语义与云路对齐不再丢弃）。"""
    s = _session(fake_asr=_FakeASR("今天天气真不错"))
    s._standby_local_judge(b"\x01" * 8000, False)
    assert len(s._silent_buf) == 1
    ts, text = s._silent_buf[0]
    assert "今天天气真不错" in text and ts > 0
    assert not s._preroll and s.gate_opened_calls == []


def test_judge_miss_partial_keeps_listening():
    """部分段未命中→不进账（继续听，收口再判）——避免半句误入背景。"""
    s = _session(fake_asr=_FakeASR("今天"))
    s._standby_local_judge(b"\x01" * 8000, True)
    assert s._silent_buf == []
