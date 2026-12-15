"""闲置档：聆听 / 值守二选一 + 聆听自动降值守（2026-12-11 zhp 四模式）。

共识：对话是临时态，闲置（SILENT_AUTO_S）后回「选定的闲置档」；选一次
记住，缺省值守；任意档被唤醒词叫醒都进对话。值守→聆听只能人选或模型选；
聆听→值守可自动降——选定满一个窗口、窗口内转写出的句子稀疏就降。

纯逻辑在 voice/rest_mode.py，这里锁：落盘读写、降档判据、会话接线
（选/回/降三件事各自该动什么、不该动什么）。
"""
from __future__ import annotations

import json
from collections import deque
from unittest.mock import patch

import pytest

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import rest_mode
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.web_voice import WebVoiceSession

W = voice_settings.LISTEN_DOWNGRADE_WINDOW_S
N = voice_settings.LISTEN_DOWNGRADE_MAX_UTTS


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False)
    return PerceptionConfig(enabled=True, asr_provider="glm",
                            stream_asr_provider="volc_sauc")


def _session(cfg, pushed, tmp_path, monkeypatch, detector: bool = False):
    """真实会话；闲置档落盘指到 tmp（不碰仓库 apps/），探测器按需打桩。"""
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    monkeypatch.setattr(type(session), "_rest_mode_path",
                        lambda self: tmp_path / "voice_rest.json")
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: detector)
    return session


def _idle_past_threshold(session) -> None:
    """把本轮对话的计时基准回拨到闲置阈值之前。"""
    session._last_agent_spoke_at -= voice_settings.SILENT_AUTO_S + 1.0
    session._voice_epoch_at = session._last_agent_spoke_at
    session._dialogue_entered_at = session._last_agent_spoke_at


# ── 纯逻辑 ─────────────────────────────────────────────────────────────────


def test_rest_mode_file_roundtrip_and_default(tmp_path):
    path = tmp_path / "voice_rest.json"
    assert rest_mode.load(path) is True                  # 没选过=缺省值守
    rest_mode.save(path, False)
    assert rest_mode.load(path) is False
    rest_mode.save(path, True)
    assert json.loads(path.read_text()) == {"persist": True}
    path.write_text("{not json", encoding="utf-8")
    assert rest_mode.load(path) is True                  # 读坏了回缺省，不抛


def test_listen_downgrade_rule():
    import time
    now = time.time()
    few = [now - 60, now - 120, now - 180]
    due = rest_mode.listen_downgrade_due(
        now=now, selected_at=now - W - 1, utt_times=few,
        window_s=W, max_utts=N)
    assert due == 3                                       # 满窗口且稀疏 → 降，返回句数
    assert rest_mode.listen_downgrade_due(
        now=now, selected_at=now - W + 1, utt_times=few,
        window_s=W, max_utts=N) is None                   # 选定没满一个窗口
    busy = [now - i for i in range(N + 1)]
    assert rest_mode.listen_downgrade_due(
        now=now, selected_at=now - W - 1, utt_times=busy,
        window_s=W, max_utts=N) is None                   # 话多：留着聆听
    edge = [now - i for i in range(N)]
    assert rest_mode.listen_downgrade_due(
        now=now, selected_at=now - 2 * W, utt_times=edge,
        window_s=W, max_utts=N) == N                      # 「20 以内」含 20
    stale = [now - W - 5] * 50                            # 窗口外的不算
    assert rest_mode.listen_downgrade_due(
        now=now, selected_at=now - 2 * W, utt_times=stale,
        window_s=W, max_utts=N) == 0


# ── 会话接线：选 / 回 ──────────────────────────────────────────────────────


def test_rest_defaults_to_standby_and_remembered_across_sessions(
        cfg, tmp_path, monkeypatch):
    pushed: list = []
    s1 = _session(cfg, pushed, tmp_path, monkeypatch)
    assert s1._rest_persist_now() is True                 # 缺省值守
    s1.enter_silent_period(minutes=0, persist=False, rest=False, reason="人类手动设置")
    assert s1._in_silent() and s1._in_standby() is False  # 聆听档
    assert json.loads((tmp_path / "voice_rest.json").read_text()) == {"persist": False}
    s2 = _session(cfg, [], tmp_path, monkeypatch)
    assert s2._rest_persist_now() is False                # 新会话记着人选的是聆听


def test_auto_return_goes_to_selected_rest_mode_without_reselecting(
        cfg, tmp_path, monkeypatch):
    """自动回档不改选：人选聆听 → 闲置回聆听，记住的仍是聆听；人选值守同理。"""
    pushed: list = []
    session = _session(cfg, pushed, tmp_path, monkeypatch)
    session.enter_silent_period(minutes=0, persist=False, rest=False)   # 人选聆听
    session.end_silent_period(trigger="唤醒词")
    _idle_past_threshold(session)
    session._flush_tick()
    assert session._in_silent() and session._silent_persist is False
    assert json.loads((tmp_path / "voice_rest.json").read_text()) == {"persist": False}

    session.end_silent_period(trigger="x")
    session.enter_silent_period(minutes=0, persist=True, rest=True)     # 人选值守
    session.end_silent_period(trigger="x")
    _idle_past_threshold(session)
    session._flush_tick()
    assert session._in_silent() and session._silent_persist is True
    assert json.loads((tmp_path / "voice_rest.json").read_text()) == {"persist": True}


def test_startup_intent_counts_as_a_selection(cfg, tmp_path, monkeypatch):
    """页面带着上次收音状态重开（mode=silent/persist）=人选的闲置档。"""
    pushed: list = []
    session = _session(cfg, pushed, tmp_path, monkeypatch, detector=True)
    session._apply_startup_silent_intent("persist")
    assert session._in_standby() and session._rest_persist_now() is True
    session.end_silent_period(trigger="x")                 # 意图只在会话建立时施加一次
    session._apply_startup_silent_intent("silent")
    assert session._in_standby() is False and session._rest_persist_now() is False
    # 不带意图（点的是对话）：不动记住的那一档
    session.end_silent_period(trigger="x")
    session._apply_startup_silent_intent(None)
    assert not session._in_silent() and session._rest_persist_now() is False


def test_listen_wake_enters_dialog_with_background_summary(cfg, tmp_path, monkeypatch):
    """聆听档：含唤醒词的那句经汇总出口投递（带背景），投出即进对话。"""
    import time
    pushed: list = []
    session = _session(cfg, pushed, tmp_path, monkeypatch)
    session._silent_keywords = ["小满"]                   # 哨兵词表（实例名）
    session.enter_silent_period(minutes=0, persist=False)
    session._silent_buf.append((time.time() - 30, "说话人：刚才我们聊到预算"))   # 隔 30s=背景
    with patch("infrastructure.perception.voice_router.emit_segment_to_instance",
               return_value=7) as mock_emit, patch(
        "infrastructure.perception.web_voice.is_tts_active", return_value=False):
        session._on_sentence("小满，帮我查下日程")          # 云端转出唤醒句 → 句级哨兵
        session._flush_pending(force=True)
    assert mock_emit.call_count == 1                      # 只投一次（汇总），常规出口不重投
    text = mock_emit.call_args.args[1]
    assert "[背景]" in text and "小满，帮我查下日程" in text
    assert session._in_silent() is False                 # 任意档被唤醒词叫醒都进对话


# ── 会话接线：自动降档 ──────────────────────────────────────────────────────


def _listen_for(cfg, tmp_path, monkeypatch, pushed, seconds: float):
    session = _session(cfg, pushed, tmp_path, monkeypatch, detector=True)
    session.enter_silent_period(minutes=0, persist=False, rest=False)   # 人选聆听
    session._rest_selected_at -= seconds                   # 选定已满这么久
    session._voice_epoch_at -= seconds
    return session


def test_listen_downgrades_to_standby_after_a_quiet_hour(cfg, tmp_path, monkeypatch):
    """选定聆听满一小时、期间只有几句话 → 自动降值守：记住并落盘，正在
    聆听就地切值守，页面上收到降档标记。"""
    pushed: list = []
    session = _listen_for(cfg, tmp_path, monkeypatch, pushed, W + 1)
    for _ in range(3):
        session.feed_sentence("随便说一句")
    session._flush_tick()
    assert session._rest_persist_now() is True
    assert session._in_standby() is True
    assert json.loads((tmp_path / "voice_rest.json").read_text()) == {"persist": True}
    note = [m for m in pushed if m.get("type") == "silent_enter"][-1]
    assert note["persist"] is True and note["downgraded"] is True
    assert "近一小时只有 3 句话" in note["note"]


def test_listen_stays_when_the_hour_is_busy(cfg, tmp_path, monkeypatch):
    pushed: list = []
    session = _listen_for(cfg, tmp_path, monkeypatch, pushed, W + 1)
    for _ in range(N + 1):
        session.feed_sentence("随便说一句")
    session._flush_tick()
    assert session._rest_persist_now() is False
    assert session._in_silent() and session._in_standby() is False   # 还在聆听
    assert not (tmp_path / "voice_rest.json").read_text().count("true")


def test_no_downgrade_before_the_window_or_for_standby(cfg, tmp_path, monkeypatch):
    pushed: list = []
    session = _listen_for(cfg, tmp_path, monkeypatch, pushed, W - 1)
    session._flush_tick()
    assert session._rest_persist_now() is False          # 选定还没满一小时
    session._rest_persist_now()
    session._rest_persist = True                         # 选的是值守：没有降档这回事
    session._rest_downgrade_tick()
    assert session._rest_persist is True


def test_downgrade_in_dialog_only_flips_the_selection(cfg, tmp_path, monkeypatch):
    """降档那一刻正在对话：只改记住的那一档（不打断对话），闲置后回值守。"""
    pushed: list = []
    session = _listen_for(cfg, tmp_path, monkeypatch, pushed, W + 1)
    session.end_silent_period(trigger="唤醒词")           # 对话中
    session._rest_downgrade_tick()
    assert session._rest_persist_now() is True
    assert not session._in_silent()                      # 没被打断
    _idle_past_threshold(session)
    session._flush_tick()
    assert session._in_standby() is True                 # 闲置后回的是值守


def test_restart_does_not_reset_the_downgrade_clock(cfg, tmp_path, monkeypatch):
    """聆听是上个会话选的（重启后从盘上恢复）：窗口至少要盖住本会话观测期，
    但不算「重新选过」——重启后满一小时照样降。"""
    rest_mode.save(tmp_path / "voice_rest.json", False)
    pushed: list = []
    session = _session(cfg, pushed, tmp_path, monkeypatch)
    session.enter_silent_period(minutes=0, persist=False)          # 自动回档：不带 rest
    session._voice_epoch_at -= W + 1                                # 本会话已跑满一小时
    session._flush_tick()
    assert session._rest_persist_now() is True


def test_utterance_counter_keeps_only_the_window(cfg, tmp_path, monkeypatch):
    import time
    pushed: list = []
    session = _session(cfg, pushed, tmp_path, monkeypatch)
    session._utt_times = deque([time.time() - W - 5] * 30)         # 窗口外的旧账
    session._note_utterance()
    assert list(session._utt_times) == [session._utt_times[-1]]    # 只留最近窗口
