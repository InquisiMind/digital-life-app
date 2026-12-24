"""自动静默触发条件单测（2026-11-14 zhp 澄清语义 + 模块化纠偏锁定）。

触发条件=「当前这轮对话里，模型超阈值未出声」（基准=模型开口锚+零活动纪元
+本轮对话起点，三方 max；阈值=voice_settings.SILENT_AUTO_S，11-29 zhp
60s→180s，12-07 zhp 调回 90s）。用例里的时长一律相对阈值写，不写死秒数。

解耦语义（zhp 纠偏）：_dialogue_entered_at（本轮对话起点）是**状态机字段**，
在唯一转移点 end_silent_period 刷新、开局=纪元；看门狗只消费它，唤醒词/
模型开口/手动哪条路进的对都不需要知道计时器存在——任何进对话的路天然
获得新的开口窗（11-11"唤醒即被拉回静默"的根）。

改制要点：
  1. 本人说话（对话活动锚）不续窗——实案：游戏解说声过声纹门被当人
     说话，对话锚被连续刷新令静默永不触发；
  2. 进入对话 = 模型获得新的发言窗口（状态机转移点刷新）。

2026-12-24 zhp「之前是因为识别不出我还是背景音，所以才这样了。但如果能识别
出来的人，等于已注册声纹人，那就没问题了」：第 1 条收窄成「认不出的人不续窗」——
说话人标注在管「是谁」时，认出是注册成员说的那句也续窗（下面的用例）。
"""
from __future__ import annotations

import logging
import time
from unittest.mock import patch

from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.web_voice import WebVoiceSession

_ME = {"who": "me", "name": "浩普", "label": "浩普", "score": 0.71, "line": 0.55, "n_ref": 5}
_OTHER = {"who": "other", "name": "", "label": "其他说话人", "score": 0.31, "line": 0.55, "n_ref": 5}


def _session():
    def _mk():
        cfg = PerceptionConfig()
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-auto-silent", config=cfg,
                                   push_client=lambda p: None)

    return _mk()


def test_auto_silent_threshold_is_ninety_seconds():
    """阈值是产品决定：模型 90s 没出声即自动进静默（12-07 zhp 180s→90s）。"""
    assert voice_settings.SILENT_AUTO_S == 90.0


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
    """窗内不静默：模型差半分钟到阈值没开口 → 还不静默。"""
    sess = _session()
    now = time.time()
    ago = voice_settings.SILENT_AUTO_S - 30.0
    assert ago > 0, "阈值变了请同步本用例的语义说明"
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


# ── 注册成员说话续窗（2026-12-24）────────────────────────────────────────────

def _over_threshold(sess, now: float) -> None:
    """模型超阈值没开口：原来的三个基准都推到阈值之前——下面的用例只动「注册成员说话」。"""
    over = voice_settings.SILENT_AUTO_S + 60.0
    sess._last_agent_spoke_at = now - over
    sess._voice_epoch_at = now - 300.0 - over
    sess._dialogue_entered_at = now - 300.0 - over


def _voiceprint(sess, on: bool):
    """说话人标注在 / 不在管「是谁」——用例自己定，不读系统配置。"""
    return patch.object(sess, "_speaker_tag_on", return_value=on)


def test_recognized_member_speech_extends_window():
    """声纹在管「是谁」、阈值内有一句认出是注册成员说的 → 不静默；从那句起再数一个阈值。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    sess._member_spoke_at = now - (voice_settings.SILENT_AUTO_S - 30.0)
    with _voiceprint(sess, True):
        sess._maybe_auto_silent()
    assert sess._in_silent() is False
    # 认出那句也过了阈值 → 照样静默
    sess._member_spoke_at = now - voice_settings.SILENT_AUTO_S - 1.0
    with _voiceprint(sess, True):
        sess._maybe_auto_silent()
    assert sess._in_silent() is True


def test_voiceprint_off_keeps_the_old_rule():
    """声纹没在管「是谁」：就算记过「注册成员说话」也不续窗——判据同 11-14。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    sess._member_spoke_at = now - 1.0
    with _voiceprint(sess, False):
        sess._maybe_auto_silent()
    assert sess._in_silent() is True


def test_unreadable_voiceprint_switch_never_breaks_the_tick():
    """声纹开关读不出来：当没开、照 11-14 静默——看门狗排在节拍头上，不许往外抛
    （抛了这一拍后面的投递一起没）。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    sess._member_spoke_at = now - 1.0
    with patch.object(sess, "_speaker_tag_on", side_effect=RuntimeError("boom")):
        sess._maybe_auto_silent()      # 不抛
    assert sess._in_silent() is True


def test_recognized_member_is_noted_when_the_tag_is_adopted():
    """认出是注册成员 → 记时刻；认成别人 / 混 / 判不了 → 不记。"""
    sess = _session()
    for tag in (_OTHER, {"who": "mixed", "label": "混"}, {"who": "", "why": "short"}):
        with patch.object(sess, "_tag_from_pcm", return_value=dict(tag)):
            sess._tag_speaker(b"x")
        assert sess._member_spoke_at == 0.0, tag["who"] or tag.get("why")
    with patch.object(sess, "_tag_from_pcm", return_value=dict(_ME)):
        sess._tag_speaker(b"x")
    assert abs(sess._member_spoke_at - time.time()) < 5.0


def test_other_speaker_does_not_keep_the_dialogue_open():
    """认成别人：照 11-14，不续窗。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    with patch.object(sess, "_tag_from_pcm", return_value=dict(_OTHER)):
        sess._tag_speaker(b"x")
    with _voiceprint(sess, True):
        sess._maybe_auto_silent()
    assert sess._in_silent() is True


def test_recognized_member_keeps_the_dialogue_open():
    """她超阈值没出声，但这句认出是注册成员说的 → 不回待机。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    with patch.object(sess, "_tag_from_pcm", return_value=dict(_ME)):
        sess._tag_speaker(b"x")
    with _voiceprint(sess, True):
        sess._maybe_auto_silent()
    assert sess._in_silent() is False


def test_carried_conclusion_is_not_a_claim():
    """投出时没判出来、照抄上一句的「是我」：显示名照旧沿用，但不算这句话的认领，不续窗。"""
    sess = _session()
    now = time.time()
    _over_threshold(sess, now)
    sess._last_confident_tag = dict(_ME)
    with _voiceprint(sess, True):
        _label, tag = sess._tag_pending_for_flush(web_voice._unknown_speaker())
        sess._maybe_auto_silent()
    assert tag["who"] == "me"
    assert sess._member_spoke_at == 0.0
    assert sess._in_silent() is True
    # 对照：停嘴时后台真判出来的那句，走同一个口，记
    sess._tag_pre = {"bg": 0, "tag": dict(_ME), "at": time.time()}
    with _voiceprint(sess, True):
        sess._tag_pending_for_flush(web_voice._unknown_speaker())
    assert abs(sess._member_spoke_at - time.time()) < 5.0


def test_reason_names_the_member_rule_when_voiceprint_is_on(caplog):
    """回待机的原因写全：声纹开着时多一句「期间没听到注册成员」，关着时原文不变。"""
    expect = f"自动静默：模型 {int(voice_settings.SILENT_AUTO_S)}s 未说话"
    sess = _session()
    _over_threshold(sess, time.time())
    with _voiceprint(sess, True), caplog.at_level(logging.INFO):
        sess._maybe_auto_silent()
    assert sess._in_silent() is True
    assert expect + "、期间没听到注册成员" in caplog.text

    sess = _session()
    _over_threshold(sess, time.time())
    with _voiceprint(sess, False), caplog.at_level(logging.INFO):
        sess._maybe_auto_silent()
    assert expect + " (persist=" in caplog.text
