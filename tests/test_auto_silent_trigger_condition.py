"""自动静默触发条件单测（2026-11-14 zhp 澄清语义 + 模块化纠偏锁定）。

触发条件=「当前这轮对话里，模型超阈值未出声」（基准=模型开口锚+零活动纪元
+本轮对话起点，三方 max；阈值=voice_settings.SILENT_AUTO_S，2026-11-29
zhp 拍板 60s→180s）。用例里的时长一律相对阈值写，不写死秒数。

解耦语义（zhp 纠偏）：_dialogue_entered_at（本轮对话起点）是**状态机字段**，
在唯一转移点 end_silent_period 刷新、开局=纪元；看门狗只消费它，唤醒词/
模型开口/手动哪条路进的对都不需要知道计时器存在——任何进对话的路天然
获得新的开口窗（11-11"唤醒即被拉回静默"的根）。

改制要点：
  1. 本人说话（对话活动锚）不续窗——实案：游戏解说声过声纹门被当人
     说话，对话锚被连续刷新令静默永不触发；
  2. 进入对话 = 模型获得新的发言窗口（状态机转移点刷新）。
"""
from __future__ import annotations

import time
from unittest.mock import patch

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.web_voice import WebVoiceSession


def _session():
    def _mk():
        cfg = PerceptionConfig()
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-auto-silent", config=cfg,
                                   push_client=lambda p: None)

    return _mk()


def test_auto_silent_threshold_is_three_minutes():
    """阈值是产品决定：模型 180s 没出声才自动进静默（2026-11-29 zhp，60s→180s）。"""
    assert voice_settings.SILENT_AUTO_S == 180.0


def test_dialogue_voice_no_longer_extends_window():
    """本人刚说过话、但模型已超阈值未开口 → 照样进静默（对话锚退役）。"""
    sess = _session()
    now = time.time()
    over = voice_settings.SILENT_AUTO_S + 60.0           # 超出阈值的时长
    sess._last_dialogue_voice_at = now - 1.0     # 本人 1s 前刚"说话"
    sess._last_agent_spoke_at = now - over       # 模型超阈值没开口
    sess._voice_epoch_at = now - 300.0 - over
    sess._dialogue_entered_at = now - 300.0 - over
    sess._maybe_auto_silent()
    assert sess._in_silent() is True


def test_agent_recent_speech_blocks():
    """模型 10s 前开过口 → 不静默。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = now - 10.0
    sess._voice_epoch_at = now - 300.0
    sess._dialogue_entered_at = now - 300.0
    sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_below_threshold_does_not_enter_silent():
    """窗口确实是 180s：模型 150s 没开口（旧阈值下早该静默）→ 还不静默。"""
    sess = _session()
    now = time.time()
    ago = voice_settings.SILENT_AUTO_S - 30.0
    assert ago > 60.0, "阈值变了请同步本用例的语义说明"
    sess._last_agent_spoke_at = now - ago
    sess._voice_epoch_at = now - ago
    sess._dialogue_entered_at = now - ago
    sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_dialogue_entry_grants_fresh_window():
    """静默→对话转移点刷新轮次起点：模型上次开口是很久前，刚退静默
    → 不被立刻拉回静默（11-11"唤醒即被拉回"防抖，由状态机字段接住，
    与具体入口无关）。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = now - 3600.0     # 模型上一次开口是很久前
    sess._voice_epoch_at = now - 7200.0
    sess.enter_silent_period(minutes=5, reason="测试")
    assert sess._in_silent() is True
    time.sleep(0.001)
    sess.end_silent_period(trigger="唤醒词")     # 状态机唯一转移点
    sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_never_spoke_epoch_fallback():
    """开麦即静默兜底：模型从未开口，纪元已超阈值 → 进静默
    （零凭据黑洞实案：LLM 挂死无回复的会话也能自动静默）。"""
    sess = _session()
    now = time.time()
    sess._last_agent_spoke_at = 0.0
    sess._voice_epoch_at = now - voice_settings.SILENT_AUTO_S - 60.0
    sess._dialogue_entered_at = now - voice_settings.SILENT_AUTO_S - 60.0
    sess._maybe_auto_silent()
    assert sess._in_silent() is True
