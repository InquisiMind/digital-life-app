"""断点续播 tool 契约（2026-12-01 zhp 需求3）。

误打断续播——打断看起来是真的之后，模型判"其实是误打断"可手动从
打断点续播（与 2.5s 自动恢复同一套账本，触发方不同）。

仿 test_barge_in_hold：会话替身不跑真实感知链，只验证判定逻辑。
"""
from __future__ import annotations

import time

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice
from infrastructure.perception.web_voice import WebVoiceSession


class _FakeBuf:
    def __init__(self, pending: bool = False):
        self._pending = pending

    def pending_content(self) -> bool:
        return self._pending


class _FakeSession(WebVoiceSession):
    """最小会话替身：只带续播方法用到的状态。"""

    def __init__(self):
        self.instance_id = "iid-u"
        self._vad_speech_started_at = 0.0
        self._last_partial_new_at = 0.0
        self._untranscribed_emitted_at = 0.0
        self._pending_speaker_label = "zhp"
        self._buf = _FakeBuf()
        self._interrupted_at_seq = None
        self._interrupted_at = 0.0
        self._breakpoint_closed = False
        self._recovery_at = 0.0
        self.emitted: list = []
        self.pushed: list = []

    def _emit_to_instance(self, text, **kwargs):   # noqa: D401
        self.emitted.append((text, kwargs))

    def _push(self, msg):
        self.pushed.append(msg)


@pytest.fixture
def no_tts(monkeypatch):
    """TTS 出口桩：voice_output 函数与 web_tts 语音选择都不走真实通道。"""
    calls: dict = {"collect": [], "speak": []}

    def _collect(iid, after_seq=None):
        calls["collect"].append(after_seq)
        return calls.get("texts", ["段一", "段二"])

    def _speak(text, voice=None, rate=None, instance_id=None):
        calls["speak"].append(text)
        return True

    monkeypatch.setattr(vo, "collect_recovery_texts", _collect)
    monkeypatch.setattr(vo, "speak", _speak)
    monkeypatch.setattr(vo, "get_tts_voice", lambda iid: "fallback-voice")
    monkeypatch.setattr(web_voice, "web_tts_voice", lambda iid: "web-voice")
    monkeypatch.setattr(web_voice, "web_tts_rate", lambda: "+10%")
    return calls


# ── 断点续播 ─────────────────────────────────────────────────────


def test_resume_without_breakpoint_errors():
    s = _FakeSession()
    res = WebVoiceSession.resume_tts_playback(s)
    assert res["ok"] is False
    assert "被打断" in res["error"]


def test_resume_after_breakpoint_closed_errors():
    """断点已随对方新输入带出作废（close_breakpoint 语义）→ 不续播。"""
    s = _FakeSession()
    s._interrupted_at_seq = 5
    s._interrupted_at = time.time() - 10
    s._breakpoint_closed = True
    res = WebVoiceSession.resume_tts_playback(s)
    assert res["ok"] is False


def test_resume_stale_breakpoint_errors():
    """打断超过 5 分钟 → 时机已过（对话早已走到别处）。"""
    s = _FakeSession()
    s._interrupted_at_seq = 5
    s._interrupted_at = time.time() - 400
    res = WebVoiceSession.resume_tts_playback(s)
    assert res["ok"] is False


def test_resume_default_skips_interrupted_segment(no_tts):
    """默认从下一段起续：collect 收 seq（严格大于=跳过半截段）。"""
    s = _FakeSession()
    s._interrupted_at_seq = 5
    s._interrupted_at = time.time() - 10
    res = WebVoiceSession.resume_tts_playback(s)
    assert res["ok"] is True
    assert res["total"] == 2
    assert no_tts["collect"] == [5]
    assert len(no_tts["speak"]) == 2
    # 撤武装三件套：打断序号/时刻/自动恢复计时
    assert s._interrupted_at_seq is None
    assert s._interrupted_at == 0.0
    assert s._recovery_at == 0.0
    # 通知壳撤灰
    assert s.pushed == [{"type": "tts_resume", "count": 2}]


def test_resume_include_interrupted_replays_half_sentence(no_tts):
    """include_interrupted=true：把被打断的半截段整句重播（collect 收 seq-1）。"""
    s = _FakeSession()
    s._interrupted_at_seq = 5
    s._interrupted_at = time.time() - 10
    res = WebVoiceSession.resume_tts_playback(s, include_interrupted=True)
    assert res["ok"] is True
    assert no_tts["collect"] == [4]


def test_resume_no_unplayed_segments_errors(no_tts):
    s = _FakeSession()
    s._interrupted_at_seq = 5
    s._interrupted_at = time.time() - 10
    no_tts["texts"] = []
    res = WebVoiceSession.resume_tts_playback(s)
    assert res["ok"] is False
    assert "未播" in res["error"]
