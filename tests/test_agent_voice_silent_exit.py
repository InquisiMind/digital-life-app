"""模型开口（TTS 播放开始）→ 自动切对话模式（2026-11-11 zhp 拍板）。

zhp：模型 TTS 输出之后理论上应切到对话模式——他此时大概率会回复或
喊停，都得在对话模式才接得住，不该等人先说话。挂点=客户端上报
tts_playback state=start（壳 1.5.23 起 / 页面同协议）。
值守（persist）例外：persist 定义即"应完继续值守"，模型说完回值守。
"""
from __future__ import annotations

import time
from unittest.mock import patch

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession


def _session():
    pushed: list = []

    def _mk():
        cfg = PerceptionConfig()
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-av", config=cfg, push_client=pushed.append)

    return _mk(), pushed


def test_playback_start_exits_silent():
    """静默中模型开口 → 退静默（silent_exit trigger=模型开口）+ 对话锚刷新。"""
    sess, pushed = _session()
    sess.enter_silent_period(minutes=5, reason="测试")
    old_anchor = sess._last_dialogue_voice_at
    time.sleep(0.001)
    sess.note_agent_voice_started()
    assert sess._in_silent() is False
    assert sess._last_dialogue_voice_at > old_anchor
    exits = [p for p in pushed if p.get("type") == "silent_exit"]
    assert len(exits) == 1
    assert exits[0]["trigger"] == "模型开口"


def test_playback_start_noop_when_dialogue():
    """对话模式调用无害：不推 silent_exit、锚不回退。"""
    sess, pushed = _session()
    assert sess._in_silent() is False
    before = sess._last_dialogue_voice_at
    sess.note_agent_voice_started()
    assert not any(p.get("type") == "silent_exit" for p in pushed)
    assert sess._last_dialogue_voice_at == before  # 幂等：非静默早退不刷锚


def test_playback_start_keeps_persist():
    """值守模式模型开口不退静默——persist 定义即"应完继续值守"。"""
    sess, pushed = _session()
    sess.enter_silent_period(minutes=0, reason="值守", persist=True)
    sess.note_agent_voice_started()
    assert sess._in_silent() is True
    assert not any(p.get("type") == "silent_exit" for p in pushed)


def test_auto_silent_anchor_survives_long_queue_tail():
    """模型开口刷对话锚后，长队列播完点（未来值）兜住自动静默——
    播放尾段不中途入静默（_maybe_auto_silent 取三锚 max）。"""
    sess, _ = _session()
    sess.note_agent_voice_started()  # 非静默：锚不刷（幂等早退）
    future = time.time() + 30.0      # 模拟 30s 后才播完的队列估计
    sess.note_agent_voice_play_end(future)
    assert sess._maybe_auto_silent() is None
    assert sess._in_silent() is False  # 播完点在未来 → 不会即刻自动静默
