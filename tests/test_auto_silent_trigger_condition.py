"""自动静默触发条件单测（2026-11-14 zhp 澄清语义锁定）。

触发条件=「模型 60s 未说话」（基准=模型开口锚+零活动纪元+唤醒宽限三方 max）。
本次改制要点：
  1. 本人说话（对话活动锚）不再续窗——实案：游戏解说声过声纹门被当人
     说话，对话锚被连续刷新令静默永不触发；
  2. 唤醒宽限锚接 11-11「唤醒即被拉回静默」防抖职责：关键词退静默给
     模型新的 60s 开口窗。
"""
from __future__ import annotations

import time
from unittest.mock import patch

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession


def _session():
    def _mk():
        cfg = PerceptionConfig()
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-auto-silent", config=cfg,
                                   push_client=lambda p: None)

    return _mk()


def test_dialogue_voice_no_longer_extends_window():
    """本人刚说过话、但模型已 120s 未开口 → 照样进静默（对话锚退役）。"""
    sess = _session()
    now = time.time()
    sess._last_dialogue_voice_at = now - 1.0     # 本人 1s 前刚"说话"
    sess._last_agent_spoke_at = now - 120.0      # 模型 120s 没开口
    sess._voice_epoch_at = now - 300.0
    sess._silent_wake_grace_at = 0.0
    sess._maybe_auto_silent()
    assert sess._in_silent() is True


def test_agent_recent_speech_blocks():
    """模型 10s 前开过口 → 不静默。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = now - 10.0
    sess._voice_epoch_at = now - 300.0
    sess._silent_wake_grace_at = 0.0
    sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_wake_grace_blocks_flap():
    """唤醒宽限：关键词退静默 5s 后模型还没开口 → 不被立刻拉回静默
    （11-11"唤醒即被拉回"防抖语义由宽限锚接住）。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = now - 3600.0     # 模型上一次开口是很久前
    sess._voice_epoch_at = now - 7200.0
    sess._silent_wake_grace_at = now - 5.0       # 刚被唤醒词叫醒 5s
    sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_never_spoke_epoch_fallback():
    """开麦即静默兜底：模型从未开口，纪元 120s 前 → 进静默
    （零凭据黑洞实案：LLM 挂死无回复的会话也能自动静默）。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = 0.0
    sess._voice_epoch_at = now - 120.0
    sess._silent_wake_grace_at = 0.0
    sess._maybe_auto_silent()
    assert sess._in_silent() is True
