"""已投递旧句的迟到 definite 不再抬作废水位（2026-12-27 f9c4e6a3「seq55-58 整轮误杀」）。

事故两轮同形（10:37/10:38 浩普抢话）：抢话 partial 投出（deliver-stop 抬水位）
→ 新回复 armed → 同句 definite 迟到，队列预演不收（definite-fully-delivered /
interval-rewrite-drop）→ _confirm_void_watermark 仍被调用，开口时刻已被 flush
封口清零 → now 回退把水位越过 armed 时刻 → 新回复 4 句全部 stale 静音。

根因=当前最强候选（迟到 definite 的 now 回退越过新回复 armed 时刻），待复现
与回归验证闭环。本文件锁的是修复行为：归属门 _confirm_void_watermark_on_sentence
（队列不收=归属旧句 → 不抬；真新句/raw 档行为不变），不改任何 reply_ts、
不回退水位，真打断由打断门/deliver-stop 在判决时刻自己抬不受影响。
"""
from __future__ import annotations

import logging
import time

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice as wv
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession


class _Buf:
    def __init__(self, text: str = ""):
        self._text = text
        self.first_pending_at = 0.0

    def pending_content(self) -> bool:
        return bool(self._text)

    def consume(self, force: bool = False) -> str:
        t, self._text = self._text, ""
        return t

    def compact(self) -> None:
        pass


def _session() -> WebVoiceSession:
    """最小会话替身：只备齐归属门/水位/收货三出口所需状态。"""
    s = object.__new__(WebVoiceSession)
    s.instance_id = "iid-wm"
    s._sens = {}
    s._agent_recent_text = ""
    s._last_echo_gate_text = ""
    s._last_playback_signal_at = 0.0
    s._last_tts_sent_at = 0.0
    s._last_agent_spoke_at = 0.0
    s._voiceprint_matched = False
    s._dropped_echo = 0
    s._push = lambda item: None
    s.debug_log = lambda *a, **kw: None
    s._buf = _Buf()
    s._pending_speaker = "s"
    s._pending_speaker_label = "未知说话人"
    s._vad_speech_started_at = 0.0
    s._utterance_open = False
    s._vad = type("V", (), {"available": False})()
    s._last_vad_speech_at = 0.0
    s._last_definite_at = 0
    s._turn_timing = None
    s._transcript_lines = []
    s._utterance_seq = 0
    s._utterance_log = []
    s._user_interrupted = False
    s._low_coverage_streak = 0
    s._interrupted_agent_text = []
    s._playback_stopped_at = None
    s._in_silent = lambda: False
    s._last_dialogue_voice_at = 0.0
    s._last_emit_at = 0.0
    s._last_flush_at = 0.0
    s._void_reply_ts = 0.0
    s._last_submit_ts = 0.0
    s._gate_open = False
    s._consumed_abs_hi = 0
    s._ledger_pending_ed = 0
    s._pcm_dropped = 0
    s._pcm_ring = []
    s._vad_is_user = None
    s._held_tts = []
    s._log_stuck_if_any = lambda: None
    s._emit_to_instance = lambda *a, **kw: None
    return s


def _hub_with(session) -> WebVoiceHub:
    hub = WebVoiceHub()
    hub._session = session
    return hub


def _floor_session() -> WebVoiceSession:
    """floor 门替身：核心在跑、speak_decision 恒放行（打断判决不在本单范围）。"""
    s = _session()
    s._core = object()
    s._core_event = lambda *a, **kw: "speak"   # 非 None 非 YIELD = 可播
    return s


@pytest.fixture(autouse=True)
def _speaker_on(monkeypatch):
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: False)


# ── 归属门本体 ───────────────────────────────────────────────────


def test_late_definite_of_delivered_does_not_raise(caplog):
    """同句迟到 definite（队列不收）不再抬水位——事故回归锁。

    场景复刻 10:37 批：deliver-stop 抬水位 1798339058.52 → flush 封口清零
    开口 → definite 到（queue_took=False）→ 水位必须原地不动。"""
    s = _session()
    t_stop = 1798339058.52
    s._void_reply_ts = t_stop
    s._vad_speech_started_at = 0.0
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s._confirm_void_watermark_on_sentence(
            "醉小满现在啥情况", source="queue", queue_took=False)
    assert s._void_reply_ts == t_stop
    assert any("void watermark held back" in r.message for r in caplog.records)


def test_new_sentence_definite_still_raises():
    """真新句（队列收下）照旧抬到开口时刻——归属门不吞真抢话。"""
    s = _session()
    t_open = time.time() - 8
    s._vad_speech_started_at = t_open
    s._void_reply_ts = t_open - 60
    s._confirm_void_watermark_on_sentence(
        "你先停一下我说", source="queue", queue_took=True)
    assert s._void_reply_ts == t_open


def test_accepted_definite_without_vad_keeps_confirm_contract():
    """队列收下但 VAD 漏开口：确认制本体契约保持（抬到确认时刻）——
    归属门只拦「不收」这一族，不动 _confirm_void_watermark 自身语义。"""
    s = _session()
    s._vad_speech_started_at = 0.0
    before = time.time()
    s._confirm_void_watermark_on_sentence(
        "帮我看看明天天气", source="queue", queue_took=True)
    assert s._void_reply_ts >= before


def test_raw_source_keeps_legacy_behavior():
    """raw 档（本地/交棒无队列账本）不判归属，行为同旧：照常抬。"""
    s = _session()
    t_open = time.time() - 8
    s._vad_speech_started_at = t_open
    s._void_reply_ts = t_open - 60
    s._confirm_void_watermark_on_sentence(
        "本地转写的一句", source="raw", queue_took=True)
    assert s._void_reply_ts == t_open


# ── 事故重放：armed 晚于水位的整条回复必须活下来 ─────────────────


def test_incident_replay_reply_armed_after_deliver_stop_survives():
    """partial 投出(deliver-stop 抬水位) → flush 封口清零 → 新回复 armed →
    同句迟到 definite(queue_took=False) → 新回复首片必须放行。"""
    s = _session()
    t_stop = time.time() - 1.0
    s._void_reply_ts = t_stop            # deliver-stop 抬过
    s._vad_speech_started_at = 0.0       # flush 封口清零
    t_armed = time.time() - 0.5          # 新回复 armed（晚于水位）
    s._confirm_void_watermark_on_sentence(
        "你这个 TTS 没播放啊", source="queue", queue_took=False)
    assert s._void_reply_ts == t_stop    # 水位没被抬过 armed 时刻
    sent: list = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(s)
    assert hub.push_tts_audio("iid-wm", b"w", "新回复第一句", 55, 0.0, t_armed) is True
    assert hub.push_tts_audio("iid-wm", b"w", "新回复第二句", 56, 0.0, t_armed) is True
    assert sent == ["新回复第一句", "新回复第二句"]


# ── 真打断语义保持 ───────────────────────────────────────────────


def test_real_new_round_interrupt_still_voids_old_tail():
    """真正的新一轮抢话仍作废旧尾巴：其 definite 队列照收 → 水位照抬 →
    抢话前 armed 的旧回复在 floor 门照拒。"""
    s = _floor_session()
    t_stop = time.time() - 5.0
    s._void_reply_ts = t_stop            # 上一轮抢话（deliver-stop）抬过
    t_old_armed = t_stop - 3.0           # 抢话前的旧回复
    assert s.speak_floor_verdict("上一轮的旧尾巴", 57, t_old_armed) is False
    t_open2 = time.time() - 0.2          # 新一轮开口（尚未 flush，开口时刻在）
    s._vad_speech_started_at = t_open2
    s._confirm_void_watermark_on_sentence(
        "不对不对我说的是另一件事", source="queue", queue_took=True)
    assert s._void_reply_ts == t_open2   # 真新句抬了水位
    t_mid_armed = t_stop + 0.5           # 两轮之间 armed 的回复
    assert s.speak_floor_verdict("两轮之间 armed 的回复", 58, t_mid_armed) is False
    t_new_armed = t_open2 + 0.3          # 新一轮开口后才 armed
    assert s.speak_floor_verdict("新一轮的回应", 59, t_new_armed) is True


# ── held 补播不复活旧尾巴 ────────────────────────────────────────


def test_held_tail_not_revived_by_suppressed_definite():
    """迟到 definite 被归属门抑制（水位不抬）后：抢话中扣住的旧尾巴补播仍被
    水位拦掉（水位由 deliver-stop 抬到它 armed 之后）；新回复的扣住段照常补播。"""
    s = _session()
    t_old_armed = time.time() - 2.0
    s._vad_speech_started_at = t_old_armed   # 用户开口中（此刻水位还没抬）
    s._last_vad_speech_at = time.time()      # 正在说话 → 扣住
    s._gate_open = True
    s._vad_is_user = None
    sent: list = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(s)
    assert hub.push_tts_audio("iid-wm", b"w", "抢话中扣住的旧尾巴", 60, 0.0, t_old_armed) is False
    assert len(s._held_tts) == 1
    t_stop = time.time() - 0.8
    s._void_reply_ts = t_stop                # deliver-stop 抬水位（抢话 partial 投出）
    s._vad_speech_started_at = 0.0           # flush 封口清零
    s._confirm_void_watermark_on_sentence(
        "醉小满现在啥情况", source="queue", queue_took=False)
    assert s._void_reply_ts == t_stop
    assert s._release_held_tts() == 0        # 旧尾巴 reply_ts < 水位，不复活
    assert sent == []
    t_new_armed = time.time() - 0.3          # 新回复段（armed 晚于水位）
    # flush 封口后抢话窗已关（提交即关）：新段不再扣住，直接放行
    assert hub.push_tts_audio("iid-wm", b"w", "新回复段", 61, 0.0, t_new_armed) is True
    assert sent == ["新回复段"]


# ── 三出口裁决一致 ───────────────────────────────────────────────


def test_floor_legacy_held_same_verdict_for_same_reply():
    """同一 reply_ts：floor 门 / legacy 收货门 / held 补播门裁决一致
    （读的是同一份 _void_reply_ts，归属门不改语义只少抬一次）。"""
    t_stop = time.time() - 2.0
    t_old = t_stop - 2.0
    t_new = t_stop + 0.5

    fl = _floor_session()
    fl._void_reply_ts = t_stop
    assert fl.speak_floor_verdict("旧尾巴", 62, t_old) is False
    assert fl.speak_floor_verdict("新回复", 63, t_new) is True

    leg = _session()                     # 不设 _core → floor_active False → legacy 门
    leg._void_reply_ts = t_stop
    sent: list = []
    leg._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(leg)
    assert hub.push_tts_audio("iid-wm", b"w", "旧尾巴", 64, 0.0, t_old) is False
    assert hub.push_tts_audio("iid-wm", b"w", "新回复", 65, 0.0, t_new) is True
    assert sent == ["新回复"]
