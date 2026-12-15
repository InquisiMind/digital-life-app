"""模型开口（TTS 起播）→ 自动切对话模式（2026-11-11 zhp 拍板）。

zhp：模型 TTS 输出之后理论上应切到对话模式——他此时大概率会回复或
喊停，都得在对话模式才接得住，不该等人先说话。挂点=壳上报
tts_playback state=start（壳 1.5.23 起 / 页面同协议）。
值守（persist）的口径见 voice_settings.AGENT_VOICE_ENTERS_DIALOG：on（缺省，
2026-12-12 zhp「他一说话别人就可能回，那不进对话模式进啥」）时与聆听同规矩，
起播即进对话；off/shadow（回退档）时模型开口不退值守。on 档的其余行为锁在
test_standby_kws.py「值守里小满开口」小节。

入口只有 note_browser_playback 一个（2026-12-07 收敛）：此前路由在它
之外再调一次 note_agent_voice_started，起播/播完都调。发言权模型接管
时的口径（同一条发言的后面的段不算开口）见 test_voice_gates_adapter。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession


def _session(tmp_path, monkeypatch):
    pushed: list = []
    monkeypatch.setattr(vo, "_tts_marker_path_for", lambda iid: tmp_path / f"tts_active_{iid}")

    def _mk():
        cfg = PerceptionConfig()
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-av", config=cfg, push_client=pushed.append)

    return _mk(), pushed


def test_playback_start_exits_silent(tmp_path, monkeypatch):
    """静默中模型开口 → 退静默（silent_exit trigger=模型开口）+ 对话锚刷新。"""
    sess, pushed = _session(tmp_path, monkeypatch)
    sess.enter_silent_period(minutes=5, reason="测试")
    old_anchor = sess._last_dialogue_voice_at
    time.sleep(0.001)
    sess.note_browser_playback(True)
    assert sess._in_silent() is False
    assert sess._last_dialogue_voice_at > old_anchor
    exits = [p for p in pushed if p.get("type") == "silent_exit"]
    assert len(exits) == 1
    assert exits[0]["trigger"] == "模型开口"


def test_playback_start_noop_when_dialogue(tmp_path, monkeypatch):
    """对话模式起播无害：不推 silent_exit、锚不回退。"""
    sess, pushed = _session(tmp_path, monkeypatch)
    assert sess._in_silent() is False
    before = sess._last_dialogue_voice_at
    sess.note_browser_playback(True)
    assert not any(p.get("type") == "silent_exit" for p in pushed)
    assert sess._last_dialogue_voice_at == before  # 幂等：非静默早退不刷锚


def test_playback_end_is_not_agent_voice(tmp_path, monkeypatch):
    """播完不是开口：静默期间一段播完，静默不动。"""
    sess, pushed = _session(tmp_path, monkeypatch)
    sess.enter_silent_period(minutes=0, reason="测试")
    sess.note_browser_playback(False)
    assert sess._in_silent() is True
    assert not any(p.get("type") == "silent_exit" for p in pushed)


def test_playback_start_enters_dialog_in_standby(tmp_path, monkeypatch):
    """值守模式模型开口也退静默——缺省档（on，2026-12-12 转正）：两档同一规矩。"""
    monkeypatch.delenv("ASR_AGENT_VOICE_DIALOG", raising=False)
    sess, pushed = _session(tmp_path, monkeypatch)
    sess.enter_silent_period(minutes=0, reason="值守", persist=True)
    sess.note_browser_playback(True)
    assert sess._in_silent() is False
    assert [p["trigger"] for p in pushed if p.get("type") == "silent_exit"] == ["模型开口"]


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_playback_start_keeps_persist_when_switched_off(tmp_path, monkeypatch, mode):
    """回退档（AGENT_VOICE_ENTERS_DIALOG=off/shadow）：值守不退。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", mode)
    sess, pushed = _session(tmp_path, monkeypatch)
    sess.enter_silent_period(minutes=0, reason="值守", persist=True)
    sess.note_browser_playback(True)
    assert sess._in_silent() is True
    assert not any(p.get("type") == "silent_exit" for p in pushed)


def test_auto_silent_anchor_survives_long_queue_tail(tmp_path, monkeypatch):
    """模型开口刷对话锚后，长队列播完点（未来值）兜住自动静默——
    播放尾段不中途入静默（_maybe_auto_silent 取三锚 max）。"""
    sess, _ = _session(tmp_path, monkeypatch)
    sess.note_browser_playback(True)  # 非静默：锚不刷（幂等早退）
    future = time.time() + 30.0      # 模拟 30s 后才播完的队列估计
    sess.note_agent_voice_play_end(future)
    assert sess._maybe_auto_silent() is None
    assert sess._in_silent() is False  # 播完点在未来 → 不会即刻自动静默


@pytest.mark.parametrize("gates", ["legacy"])
def test_old_gates_every_start_counts_as_voice(tmp_path, monkeypatch, gates):
    """发言权模型没接管（legacy；shadow 已随 B6 退役）：无从判断是不是同一条发言，
    每次起播都算开口——与收敛前逐格一致。"""
    from infrastructure.perception.voice import settings as voice_settings

    sess, pushed = _session(tmp_path, monkeypatch)
    sess.apply_settings({**voice_settings.DEFAULT_SETTINGS, "gates": gates})
    assert sess.gates_mode == gates and sess.floor_active is False
    sess.enter_silent_period(minutes=0, reason="测试")
    sess.note_browser_playback(True)
    assert sess._in_silent() is False
    assert [p["trigger"] for p in pushed if p.get("type") == "silent_exit"] == ["模型开口"]
