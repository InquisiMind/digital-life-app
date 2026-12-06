"""语音事实层 + 影子对账（2026-12-06 语音栈重构 B1/B3）。

事实层只记不判：区间起止、待播段记账、超时查询都要可由假时钟精确断言。
影子对账只记日志：分桶、回声尾巴、报告节流的每一格都要钉住；判定门
分歧账按话轮聚合的规则也在这里钉。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from infrastructure.perception.voice.core import VoiceCore
from infrastructure.perception.voice.facts import BYTES_PER_MS, VoiceFacts
from infrastructure.perception.voice.gates import speak
from infrastructure.perception.voice.shadow import FactsShadow
from infrastructure.perception.web_voice import WebVoiceSession

FRAME = 3200   # 100ms @ 32 B/ms


class _Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, s: float) -> None:
        self.now += s


# ── VoiceFacts ──────────────────────────────────────────────────────────────


def test_voice_span_opens_and_closes_on_frame_boundaries():
    clock = _Clock()
    facts = VoiceFacts(clock)
    facts.ingest_frame(FRAME, True)       # 人声帧 [0, 3200)
    clock.advance(0.1)
    facts.ingest_frame(FRAME, True)       # 续 [0, 6400)
    clock.advance(0.1)
    facts.ingest_frame(FRAME, False)      # 静音帧：人声在 6400 处结束
    assert facts.pos == 3 * FRAME
    assert facts.voice_active is False
    assert len(facts.voice) == 1
    span = facts.voice[0]
    assert (span.start_pos, span.end_pos) == (0, 2 * FRAME)
    assert span.duration_ms() == 200.0
    assert span.start_at == 1_000.0 and span.end_at == 1_000.2


def test_voice_frame_without_evidence_closes_span():
    """VAD 不可用（None）不是"有人声"：进行中的人声区间关闭。"""
    facts = VoiceFacts(_Clock())
    facts.ingest_frame(FRAME, True)
    facts.ingest_frame(FRAME, None)
    assert facts.voice_active is False
    assert facts.voice[0].end_pos == FRAME


def test_playback_interval_from_player_reports():
    clock = _Clock()
    facts = VoiceFacts(clock)
    assert facts.note_playback(True) is None
    assert facts.playing is True
    clock.advance(2.0)
    facts.ingest_frame(FRAME, False)      # 播放期间麦克风照常进帧
    closed = facts.note_playback(False)
    assert closed is not None and closed.start_pos == 0
    assert closed.end_pos == FRAME        # 收到"播完"上报时的环位
    assert facts.playing is False
    assert closed.end_at == 1_002.0
    assert facts.playback[0] is closed


def test_playback_end_without_start_is_ignored():
    facts = VoiceFacts(_Clock())
    assert facts.note_playback(False) is None
    assert facts.playing is False and len(facts.playback) == 0


def test_new_playback_start_seals_unclosed_interval():
    """上一次的"播完"上报丢了：新的"开始"先把旧区间按现在封口。"""
    facts = VoiceFacts(_Clock())
    facts.note_playback(True)
    facts.ingest_frame(FRAME, False)
    facts.note_playback(True)
    assert len(facts.playback) == 2
    assert facts.playback[0].end_pos == FRAME and facts.playback[0].open is False
    assert facts.playback[1].start_pos == FRAME and facts.playing is True


def test_pending_segments_counts_sent_but_not_started():
    facts = VoiceFacts(_Clock())
    for seq in (1, 2, 3):
        facts.note_segment_sent(seq, f"第{seq}段", 1.5)
    assert facts.pending_segments == 3
    facts.note_playback(True)
    facts.note_playback(False)
    facts.note_playback(True)
    assert facts.pending_segments == 1    # 两段已开播，一段还在排队
    facts.note_playback(False)
    facts.note_playback(True)             # 播放器多报一次开始：不为负
    assert facts.pending_segments == 0


def test_queue_cleared_drops_pending_segments():
    """停播/打断：没开播的段整批作废，账不留到下一轮。"""
    facts = VoiceFacts(_Clock())
    for seq in (1, 2, 3):
        facts.note_segment_sent(seq, f"第{seq}段", 1.5)
    facts.note_playback(True)
    assert facts.pending_segments == 2
    facts.note_queue_cleared()
    assert facts.pending_segments == 0
    facts.note_segment_sent(4, "新回复的段", 1.0)
    assert facts.pending_segments == 1    # 新账照常


def test_since_playback_end_and_voice_end():
    clock = _Clock()
    facts = VoiceFacts(clock)
    assert facts.since_playback_end() is None      # 从未播过
    assert facts.since_voice_end() is None         # 从未有人声
    facts.note_playback(True)
    assert facts.since_playback_end() is None      # 正在出声
    clock.advance(1.0)
    facts.note_playback(False)
    clock.advance(0.7)
    assert facts.since_playback_end() == pytest.approx(0.7)
    facts.ingest_frame(FRAME, True)
    assert facts.since_voice_end() is None         # 人声进行中
    clock.advance(0.3)
    facts.ingest_frame(FRAME, False)
    assert facts.since_voice_end() == pytest.approx(0.0)
    clock.advance(0.25)
    assert facts.since_voice_end() == pytest.approx(0.25)


def test_since_transcript_follows_partial_and_sentence():
    clock = _Clock()
    facts = VoiceFacts(clock)
    assert facts.since_transcript() is None        # 从未有过
    facts.note_partial("我想问")
    clock.advance(0.4)
    assert facts.since_transcript() == pytest.approx(0.4)
    clock.advance(0.4)
    facts.note_sentence("我想问一下。", 0, 900)
    assert facts.since_transcript() == pytest.approx(0.0)
    clock.advance(1.0)
    facts.note_partial("   ")                      # 空文本不是转写
    assert facts.since_transcript() == pytest.approx(1.0)


def test_played_text_is_only_what_has_started():
    """回声比对的原文 = 已起播的段：还没出声的文字收不回来。"""
    facts = VoiceFacts(_Clock())
    facts.note_segment_sent(0, "今天天气不错。")
    assert facts.played_text() == ""               # 下发 ≠ 出声
    facts.note_segment_sent(1, "适合出去走走。")
    facts.note_playback(True)
    assert facts.played_text() == "今天天气不错。"
    assert facts.current_segment.seq == 0
    facts.note_playback(False)
    assert facts.current_segment is None
    facts.note_playback(True)
    assert facts.played_text() == "今天天气不错。\n适合出去走走。"


def test_played_text_keeps_only_recent_started_segments():
    facts = VoiceFacts(_Clock(), max_started=2)
    for seq in range(4):
        facts.note_segment_sent(seq, f"第{seq}段")
        facts.note_playback(True)
        facts.note_playback(False)
    assert facts.played_text() == "第2段\n第3段"    # 早先播完的文字不再是回声原文


def test_text_records_ignore_blank_and_are_bounded():
    facts = VoiceFacts(_Clock(), max_spans=2, max_texts=2)
    facts.note_partial("   ")
    assert len(facts.partials) == 0
    facts.note_partial("甲")
    facts.note_partial("乙")
    facts.note_partial("丙")
    assert [t for _, t in facts.partials] == ["乙", "丙"]
    facts.note_sentence("一句。", 100, 900)
    assert facts.sentences[0] == (1_000.0, "一句。", 100, 900)
    facts.note_submission("帮我查天气")
    assert facts.submissions[0] == (1_000.0, "帮我查天气")
    for _ in range(3):
        facts.ingest_frame(FRAME, True)
        facts.ingest_frame(FRAME, False)
    assert len(facts.voice) == 2                  # 环形 deque：只留最近两段


def test_snapshot_positions_in_ms():
    facts = VoiceFacts(_Clock())
    facts.ingest_frame(BYTES_PER_MS * 1500, False)   # 1.5s
    assert facts.snapshot() == {
        "pos_ms": 1500,
        "playing": False,
        "voice_active": False,
        "pending_segments": 0,
        "since_playback_end": None,
        "since_voice_end": None,
        "since_transcript": None,
    }


# ── FactsShadow：播放对账（B1）─────────────────────────────────────────────


def _shadow(clock: _Clock, report_every_s: float = 10_000) -> FactsShadow:
    return FactsShadow(VoiceCore(clock=clock), clock=clock, report_every_s=report_every_s)


def _event(shadow: FactsShadow, method: str, *args, **kwargs):
    """会话适配器做的事：核心出判决 → 影子 observe 一眼。"""
    result = getattr(shadow.core, method)(*args, **kwargs)
    shadow.observe(method, result, **kwargs)
    return result


def _frames(shadow: FactsShadow, clock: _Clock, seconds: float, *,
            speech: bool = False, suspect: bool = False, marker: bool = False) -> None:
    for _ in range(int(seconds * 10)):
        clock.advance(0.1)                 # 先拨钟再采样：每帧稳定计 0.1s
        _event(shadow, "frame", FRAME, speech)
        shadow.frame(FRAME, speech, suspect, marker)


def test_shadow_buckets_split_suspect_time_around_real_playback():
    clock = _Clock()
    shadow = _shadow(clock)
    _frames(shadow, clock, 1.0)                          # 空闲
    _event(shadow, "segment_sent", 0, "第一段")
    _frames(shadow, clock, 2.0, suspect=True, marker=True)   # 合成期：未出声已判在播
    _event(shadow, "playback", started=True)
    _frames(shadow, clock, 3.0, suspect=True, marker=True)   # 出声中
    _event(shadow, "playback", started=False)
    _frames(shadow, clock, 1.5, suspect=True)                 # 余晖：已播完仍判在播
    _frames(shadow, clock, 0.5)                                # 都否
    assert shadow.seconds == {
        "both": pytest.approx(3.0),
        "suspect_pre": pytest.approx(2.0),
        "suspect_post": pytest.approx(1.5),
        "playing_only": 0.0,
        "neither": pytest.approx(1.5),
    }
    # 合成期标记文件已为真、播放器却没出声：这段时间是标记的"提前量"
    assert shadow.marker_only_s == pytest.approx(2.0)


def test_shadow_counts_playing_missed_by_suspect_and_marker():
    clock = _Clock()
    shadow = _shadow(clock)
    _event(shadow, "segment_sent", 0, "第一段")
    _event(shadow, "playback", started=True)
    _frames(shadow, clock, 2.0, suspect=False, marker=False)   # 出声但两套近似都没跟上
    assert shadow.seconds["playing_only"] == pytest.approx(2.0)
    assert shadow.marker_miss_s == pytest.approx(2.0)
    assert shadow.seconds["both"] == 0.0


def test_shadow_partial_echo_tail_after_playback_end():
    clock = _Clock()
    shadow = _shadow(clock)
    _event(shadow, "playback", started=True)
    shadow.partial("刚播的文案", is_echo=True)        # 出声中：只计数
    shadow.partial("我想问一下", is_echo=False)
    clock.advance(1.0)
    _event(shadow, "playback", started=False)
    for delay in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 8.0):
        now = clock.now
        clock.now = shadow.facts.last_playback_end_at + delay
        shadow.partial("残片", is_echo=True)          # 播完之后迟到的回声
        clock.now = now
    assert shadow.echo_partial_playing == 1
    assert shadow.non_echo_partial_playing == 1
    stats = shadow.tail_stats()
    assert stats == {"n": 11, "p50": 0.6, "p90": 1.0, "max": 8.0}


def test_shadow_ignores_echo_tail_without_playback_history():
    shadow = _shadow(_Clock())
    shadow.partial("", is_echo=True)                  # 空文本：不崩不记
    shadow.partial("像回声", is_echo=True)            # 从没播过：无"播完"可参照
    assert shadow.tail_stats() == {"n": 0, "p50": None, "p90": None, "max": None}


def test_shadow_report_throttles_when_idle_and_always_reports_stop_after_playback():
    clock = _Clock()
    shadow = _shadow(clock, report_every_s=60)
    assert shadow.report("periodic") is None          # 从没活动：不出报告
    _event(shadow, "segment_sent", 0, "第一段")
    _event(shadow, "playback", started=True)
    _event(shadow, "playback", started=False)
    assert shadow.report("periodic") is not None      # 本窗有过出声：出报告并清活动标记
    assert shadow.report("periodic") is None          # 窗口已清：再次空闲不出
    summary = shadow.report("stop")
    assert summary is not None and summary["reason"] == "stop"
    assert summary["echo_tail"]["n"] == 0


def test_shadow_report_stop_is_silent_when_never_played():
    shadow = _shadow(_Clock(), report_every_s=60)
    assert shadow.report("stop") is None


def test_shadow_periodic_report_fires_from_frame_sampling():
    clock = _Clock()
    shadow = _shadow(clock, report_every_s=1.0)
    _event(shadow, "segment_sent", 0, "第一段")
    _frames(shadow, clock, 1.2, suspect=True)         # 越过 1s 报告周期
    assert shadow.seconds["suspect_pre"] == pytest.approx(1.2)


# ── FactsShadow：判定门分歧账（B3）─────────────────────────────────────────


def test_echo_compare_counts_drop_and_keep():
    shadow = _shadow(_Clock())
    shadow.compare_echo("partial", legacy_dropped=True, new_echo=True, text="回声")
    shadow.compare_echo("partial", legacy_dropped=False, new_echo=False, text="真话")
    shadow.compare_echo("sentence", legacy_dropped=False, new_echo=True, text="分歧")
    assert shadow.gate_ledger() == {
        "echo_partial": {"agree": 2, "differ": 0, "unresolved": 0,
                         "drop|drop": 1, "keep|keep": 1},
        "echo_sentence": {"agree": 0, "differ": 1, "unresolved": 0, "keep|drop": 1},
    }


def test_interrupt_compare_aggregates_per_turn_and_ignores_who_stopped_first():
    """新门 3 个字就停、旧门成句才停 = 两边都停过 = 一致；只有一边停才是分歧。"""
    shadow = _shadow(_Clock())
    core = shadow.core
    core.segment_sent(0, "今天天气不错。")
    _event(shadow, "playback", started=True)
    # 话轮一：新门在 partial 停，旧门在 sentence 停
    v = core.transcript("我想问", final=False)
    assert v.interrupt
    shadow.observe("transcript", v, final=False)
    shadow.note_legacy_stop("sentence")
    _event(shadow, "other_done")
    # 话轮二：只有新门停
    _event(shadow, "playback", started=False)
    _event(shadow, "playback", started=True)
    v = core.transcript("等一下", final=False)
    shadow.observe("transcript", v, final=False)
    _event(shadow, "other_done")
    # 话轮三：两边都没停（对方说话时小满没在说，没人打断，不算账）
    _event(shadow, "transcript", "好的没问题", final=False)
    _event(shadow, "other_done")
    # 旧门停了但新门没有话轮（新门判它是回声）：当场记一条
    shadow.note_legacy_stop("sentence")
    assert shadow.gate_ledger()["interrupt"] == {
        "agree": 1, "differ": 2, "unresolved": 0,
        "sentence|partial": 1, "none|partial": 1, "sentence|none": 1,
    }


def test_interrupt_turn_is_closed_at_report_time():
    """出账时未收口的话轮先结账，不等它自然结束。"""
    shadow = _shadow(_Clock())
    _event(shadow, "transcript", "我想问一下", final=False)
    shadow.note_legacy_stop("sentence")
    assert "interrupt" not in shadow.gate_stats            # 话轮还没结束
    assert shadow.gate_ledger()["interrupt"]["sentence|none"] == 1


def test_play_and_stream_compare():
    shadow = _shadow(_Clock())
    shadow.compare_play(legacy_played=True, new=speak.Decision.PLAY, seq=1, text="甲")
    shadow.compare_play(legacy_played=False, new=speak.Decision.WAIT, seq=2, text="乙")
    shadow.compare_play(legacy_played=False, new=speak.Decision.PLAY, seq=3, text="丙")
    shadow.compare_stream_close()
    assert shadow.gate_ledger()["play"] == {
        "agree": 1, "differ": 1, "unresolved": 1,
        "played|play": 1, "held|wait": 1, "held|play": 1,
    }
    # 没有小满的活动、也从未有人声：新规则同意关流
    assert shadow.gate_ledger()["stream_close"] == {
        "agree": 1, "differ": 0, "unresolved": 0, "close|close": 1,
    }
    shadow.core.segment_sent(0, "第一段")
    shadow.compare_stream_close()                          # 回复进行中：新规则不关
    assert shadow.gate_combos["stream_close"] == {"close|close": 1, "close|keep": 1}


def test_play_start_blocked_is_always_a_divergence():
    shadow = _shadow(_Clock())
    shadow.note_play_start_blocked(3, "第三段")
    assert shadow.gate_ledger()["play_start_blocked"] == {
        "agree": 0, "differ": 1, "unresolved": 0, "allowed|blocked": 1,
    }


def test_differ_log_carries_kind_and_sides(caplog):
    import logging

    shadow = _shadow(_Clock())
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice.shadow"):
        shadow.compare_echo("sentence", legacy_dropped=False, new_echo=True, text="x" * 80)
        shadow.compare_echo("sentence", legacy_dropped=False, new_echo=True, text="第二条")
    lines = [r.getMessage() for r in caplog.records if "[voice-gates] differ" in r.getMessage()]
    assert len(lines) == 1                                # 限频：2 秒内只落一条
    assert "kind=echo_sentence legacy=keep new=drop" in lines[0]
    assert "x" * 30 in lines[0] and "x" * 31 not in lines[0]   # 明细截短


# ── 会话适配器 ──────────────────────────────────────────────────────────────


def test_shadow_mode_session_feeds_core_and_shadow(cfg_env, monkeypatch):
    """shadow 模式：核心自己记事实，影子挂在核心上；旧门照常执行。"""
    from infrastructure.perception import voice_output as vo

    monkeypatch.setattr(vo, "stop_playback", lambda **kw: True)
    monkeypatch.setattr(vo, "arm_cut_signal", lambda *a, **kw: None)
    pushed: list[dict] = []
    session, _, _ = cfg_env(pushed)
    assert session.gates_mode == "legacy" and session._shadow is None
    session.apply_settings({"gates": "shadow"})
    assert session.gates_mode == "shadow" and session.floor_active is False
    assert session._shadow.core is session._core
    session.note_browser_playback(True)
    session._core_event("segment_sent", 1, "第一段")
    session._on_partial("我想问一下")
    session._on_sentence("帮我查个东西。", 0, 900)
    facts = session._core.facts
    assert facts.playing is True
    assert facts.sent[0].text == "第一段"
    assert [t for _, t in facts.partials] == ["我想问一下"]
    assert facts.sentences[0][1] == "帮我查个东西。"
    assert session._shadow_broken is False and session._core_broken is False
    session._facts_hook("report", "stop")
    assert session._shadow_broken is False


def test_hooks_are_noops_on_sessions_built_without_init():
    """测试替身（object.__new__ / 自定义 __init__ 不调 super）自然跳过钩子。"""
    bare = object.__new__(WebVoiceSession)
    assert bare._core_event("frame", 3200, True) is None
    assert bare.floor_active is False and bare.gates_mode == "legacy"
    bare._facts_hook("frame", 3200, True, False, False)
    bare._facts_hook("report", "stop")
    assert bare._shadow is None and bare._shadow_broken is False


def test_shadow_error_disables_only_the_shadow(cfg_env, caplog):
    """影子出错：只停影子并留一条告警，调用方与核心不受影响。"""
    pushed: list[dict] = []
    session, _, _ = cfg_env(pushed)
    session.apply_settings({"gates": "shadow"})

    class _Broken:
        def frame(self, *a):
            raise RuntimeError("boom")

    session._shadow = _Broken()
    session._facts_hook("frame", 3200, True, False, False)   # 不向外抛
    session._facts_hook("report", "stop")                    # 已停：不再调用
    assert session._shadow_broken is True and session._core_broken is False
    assert "voice facts shadow disabled after error" in caplog.text


def test_core_error_disables_core_and_falls_back_to_legacy_gates(cfg_env, caplog):
    """核心出错：停用核心、告警、退回旧门——新门宁可失效，不能让语音哑火。"""
    pushed: list[dict] = []
    session, _, _ = cfg_env(pushed)
    session.apply_settings({"gates": "floor"})
    assert session.floor_active is True

    class _Broken:
        def transcript(self, *a, **k):
            raise RuntimeError("core boom")

    session._core = _Broken()
    assert session._core_event("transcript", "你好", final=False) is None
    assert session._core_broken is True and session.floor_active is False
    assert session.gates_mode == "floor"                    # 模式没变，只是核心停了
    assert "voice core disabled after error" in caplog.text
    # 已停：不再调用核心
    assert session._core_event("speak_decision") is None


# ── 夹具 ────────────────────────────────────────────────────────────────────


@pytest.fixture
def cfg_env(tmp_path, monkeypatch):
    """返回会话工厂：project root 指到 tmp，喂音走真实 feed_pcm。"""
    from infrastructure.perception.config import PerceptionConfig

    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setenv("DL_VOICEPRINT_OFF", "1")   # 身份判据一律"判不了"
    cfg = PerceptionConfig(enabled=True, stream_asr_provider="volc_sauc")

    def _make(pushed: list[dict]):
        with patch.object(WebVoiceSession, "start", return_value=True):
            session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append,
                                      barge_in_enabled=True)
        return session, _Clock(time.time()), pushed

    return _make
