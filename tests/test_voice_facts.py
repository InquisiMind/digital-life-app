"""语音事实层 + B1 影子对账（2026-12-06 语音栈重构 B1）。

事实层只记不判：区间起止、单调计数、超时查询都要可由假时钟精确断言。
影子对账只记日志：分桶、回声尾巴、报告节流的每一格都要钉住。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from infrastructure.perception.voice.facts import BYTES_PER_MS, VoiceFacts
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


def test_agent_text_is_the_sent_segments():
    facts = VoiceFacts(_Clock())
    facts.note_segment_sent(0, "今天天气不错。")
    facts.note_segment_sent(1, "适合出去走走。")
    full = facts.agent_text()
    assert full == "今天天气不错。\n适合出去走走。"
    assert facts.agent_text(limit=10) == full[-10:]   # 窗口=全文的最近 N 字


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
    }


# ── FactsShadow ─────────────────────────────────────────────────────────────


def _frames(shadow: FactsShadow, clock: _Clock, seconds: float, *,
            speech: bool = False, suspect: bool = False, marker: bool = False) -> None:
    for _ in range(int(seconds * 10)):
        clock.advance(0.1)                 # 先拨钟再采样：每帧稳定计 0.1s
        shadow.frame(FRAME, speech, suspect, marker)


def test_shadow_buckets_split_suspect_time_around_real_playback():
    clock = _Clock()
    shadow = FactsShadow(clock=clock, report_every_s=10_000)
    _frames(shadow, clock, 1.0)                          # 空闲
    shadow.segment_sent(0, "第一段")
    _frames(shadow, clock, 2.0, suspect=True, marker=True)   # 合成期：未出声已判在播
    shadow.playback(True)
    _frames(shadow, clock, 3.0, suspect=True, marker=True)   # 出声中
    shadow.playback(False)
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
    shadow = FactsShadow(clock=clock, report_every_s=10_000)
    shadow.segment_sent(0, "第一段")
    shadow.playback(True)
    _frames(shadow, clock, 2.0, suspect=False, marker=False)   # 出声但两套近似都没跟上
    assert shadow.seconds["playing_only"] == pytest.approx(2.0)
    assert shadow.marker_miss_s == pytest.approx(2.0)
    assert shadow.seconds["both"] == 0.0


def test_shadow_partial_echo_tail_after_playback_end():
    clock = _Clock()
    shadow = FactsShadow(clock=clock, report_every_s=10_000)
    shadow.playback(True)
    shadow.partial("刚播的文案", is_echo=True)        # 出声中：只计数
    shadow.partial("我想问一下", is_echo=False)
    clock.advance(1.0)
    shadow.playback(False)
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
    shadow = FactsShadow(clock=_Clock(), report_every_s=10_000)
    shadow.partial("", is_echo=True)                  # 空文本：不崩不记
    shadow.partial("像回声", is_echo=True)            # 从没播过：无"播完"可参照
    assert shadow.tail_stats() == {"n": 0, "p50": None, "p90": None, "max": None}


def test_shadow_report_throttles_when_idle_and_always_reports_stop_after_playback():
    clock = _Clock()
    shadow = FactsShadow(clock=clock, report_every_s=60)
    assert shadow.report("periodic") is None          # 从没活动：不出报告
    shadow.segment_sent(0, "第一段")
    shadow.playback(True)
    shadow.playback(False)
    assert shadow.report("periodic") is not None      # 本窗有过出声：出报告并清活动标记
    assert shadow.report("periodic") is None          # 窗口已清：再次空闲不出
    summary = shadow.report("stop")
    assert summary is not None and summary["reason"] == "stop"
    assert summary["echo_tail"]["n"] == 0


def test_shadow_report_stop_is_silent_when_never_played():
    shadow = FactsShadow(clock=_Clock(), report_every_s=60)
    assert shadow.report("stop") is None


def test_shadow_periodic_report_fires_from_frame_sampling():
    clock = _Clock()
    shadow = FactsShadow(clock=clock, report_every_s=1.0)
    shadow.segment_sent(0, "第一段")
    _frames(shadow, clock, 1.2, suspect=True)         # 越过 1s 报告周期
    assert shadow.seconds["suspect_pre"] == pytest.approx(1.2)


# ── 会话钩子 ────────────────────────────────────────────────────────────────


def test_session_hooks_feed_the_shadow(cfg_env):
    """正常构造的会话：喂音/下发/播放上报/转写都进事实层。"""
    pushed: list[dict] = []
    session, clock, _ = cfg_env(pushed)
    session._facts_hook("playback", True)
    session._facts_hook("segment_sent", 1, "第一段")
    session._facts_hook("partial", "我想问一下", False)
    session._facts_hook("sentence", "帮我查个东西。", 0, 900)
    assert session._shadow.facts.playing is True
    assert session._shadow.facts.agent_text() == "第一段"
    assert [t for _, t in session._shadow.facts.partials] == ["我想问一下"]
    assert session._shadow.facts.sentences[0][1] == "帮我查个东西。"
    session._facts_hook("report", "stop")
    assert session._shadow_broken is False


def test_hooks_are_noops_on_sessions_built_without_init(monkeypatch):
    """测试替身（object.__new__ / 自定义 __init__ 不调 super）自然跳过钩子。"""
    bare = object.__new__(WebVoiceSession)
    bare._facts_hook("frame", 3200, True, False, False)
    bare._facts_hook("report", "stop")
    assert bare._shadow is None and bare._shadow_broken is False


def test_shadow_error_disables_only_the_shadow(cfg_env, caplog):
    """影子出错：只停影子并留一条告警，调用方不受影响。"""
    pushed: list[dict] = []
    session, _, _ = cfg_env(pushed)

    class _Broken:
        def frame(self, *a):
            raise RuntimeError("boom")

    session._shadow = _Broken()
    session._facts_hook("frame", 3200, True, False, False)   # 不向外抛
    session._facts_hook("playback", True)                    # 已停：不再调用
    assert session._shadow_broken is True
    assert "voice facts shadow disabled after error" in caplog.text


# ── 夹具 ────────────────────────────────────────────────────────────────────


@pytest.fixture
def cfg_env(tmp_path, monkeypatch):
    """返回会话工厂：project root 指到 tmp，喂音走真实 feed_pcm。"""
    from infrastructure.perception.config import PerceptionConfig

    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    cfg = PerceptionConfig(enabled=True, stream_asr_provider="volc_sauc")

    def _make(pushed: list[dict]):
        clock = _Clock(time.time())
        with patch.object(WebVoiceSession, "start", return_value=True):
            session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append,
                                      barge_in_enabled=True)
        # 影子随会话建好后再换时钟：只影响影子，不碰会话自己的锚
        session._shadow = FactsShadow(clock=clock, report_every_s=10_000)
        return session, clock, pushed

    return _make
