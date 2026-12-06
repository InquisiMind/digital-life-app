"""语音核心（2026-12-06 语音栈重构 B3）：事实 + 发言权同锁，只出判决。

每条用例都是一个完整的"谁在说什么"的故事，用假时钟精确推进——不碰
会话、播放器、真实时间。会话适配器怎么按判决执行动作，见
test_voice_gates_adapter.py。
"""
from __future__ import annotations

import threading
import time

from infrastructure.perception.voice.core import CoreParams, VoiceCore
from infrastructure.perception.voice.floor import Holder
from infrastructure.perception.voice.gates import speak, stream

FRAME = 3200   # 100ms @ 32 B/ms
TTS_TEXT = "今天天气不错，适合出去走走。"


class _Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, s: float) -> None:
        self.now += s


def _agent_speaking(core: VoiceCore, text: str = TTS_TEXT) -> None:
    """小满开始说话：一段下发、壳上报起播。"""
    core.segment_sent(0, text)
    assert core.playback(True).blocked is False
    assert core.holder is Holder.AGENT


# ── 对方的发言权 ────────────────────────────────────────────────────────────


def test_other_takes_floor_at_three_chars_and_releases_on_submission():
    clock = _Clock()
    core = VoiceCore(CoreParams(keywords=("小满", "停")), clock=clock)
    v = core.transcript("我想", final=False)                 # 2 字：还没拿到
    assert (v.echo, v.took_floor, v.interrupt) == (False, False, False)
    v = core.transcript("我想问你", final=False)             # 满 3 字
    assert (v.took_floor, v.interrupt) == (True, False)     # 小满没在说：不是打断
    assert core.holder is Holder.OTHER
    assert core.speak_decision() is speak.Decision.YIELD
    assert core.other_done() is not None                    # 这句话出队提交
    assert core.holder is Holder.NOBODY
    assert core.speak_decision() is speak.Decision.PLAY


def test_other_interrupts_agent_by_speaking():
    core = VoiceCore(clock=_Clock())
    _agent_speaking(core)
    v = core.transcript("我想问一下", final=False)
    assert (v.interrupt, v.reason, v.handover.prev.value) == (True, "floor", "agent")
    assert core.holder is Holder.OTHER
    # 一个话轮只停一次：同一句话继续出字不再触发
    v = core.transcript("我想问一下天气", final=False)
    assert (v.took_floor, v.interrupt) == (False, False)


def test_backchannel_does_not_take_floor():
    core = VoiceCore(clock=_Clock())
    _agent_speaking(core)
    for text in ("嗯", "好的", "对对"):
        v = core.transcript(text, final=True)
        assert (v.echo, v.took_floor, v.interrupt) == (False, False, False), text
    assert core.holder is Holder.AGENT


def test_stop_command_interrupts_without_agent_speaking():
    """没在播时喊停：发言权从无人→对方，喊停零门槛照样执行打断动作
    （在飞的生成本该停）。"""
    core = VoiceCore(clock=_Clock())
    v = core.transcript("停", final=False)
    assert (v.took_floor, v.interrupt, v.reason) == (True, True, "stop-command")
    assert core.holder is Holder.OTHER


def test_keyword_under_three_chars_interrupts():
    core = VoiceCore(CoreParams(keywords=("小满",)), clock=_Clock())
    _agent_speaking(core)
    assert core.transcript("小满", final=False).interrupt is True


def test_interrupt_without_keywords_table_only_counts_chars():
    core = VoiceCore(CoreParams(), clock=_Clock())
    _agent_speaking(core)
    assert core.transcript("小满", final=False).interrupt is False
    assert core.transcript("小满在吗", final=False).interrupt is True


def test_speaker_without_eligibility_does_not_take_floor():
    """声纹明确"不是关注的人"：转写照记，发言权不动。"""
    core = VoiceCore(clock=_Clock())
    _agent_speaking(core)
    v = core.transcript("我想问一下", final=False, other_allowed=False)
    assert (v.took_floor, v.interrupt) == (False, False)
    assert core.holder is Holder.AGENT
    assert [t for _, t in core.facts.partials] == ["我想问一下"]   # 事实照记


def test_barge_in_off_keeps_agent_floor():
    """打断总开关关着：对方出字也不从小满手里拿走发言权（状态不撒谎——
    小满还在说，发言权就还在小满）。"""
    core = VoiceCore(CoreParams(barge_in=False), clock=_Clock())
    _agent_speaking(core)
    v = core.transcript("我想问一下", final=False)
    assert (v.took_floor, v.interrupt) == (False, False)
    assert core.holder is Holder.AGENT
    # 喊停指令不受总开关管：零门槛，照常停
    v = core.transcript("停", final=False)
    assert (v.took_floor, v.interrupt, v.reason) == (True, True, "stop-command")
    assert core.holder is Holder.OTHER
    # 小满没在说时照常拿
    core = VoiceCore(CoreParams(barge_in=False), clock=_Clock())
    assert core.transcript("我想问一下", final=False).took_floor is True


def test_stale_turn_released_by_frame_watchdog():
    clock = _Clock()
    core = VoiceCore(CoreParams(stale_s=8.0), clock=clock)
    core.transcript("我想问一下", final=False)
    core.frame(FRAME, True)                                  # 对方还在说
    clock.advance(30.0)
    assert core.holder is Holder.OTHER                       # 人声进行中：不收回
    core.frame(FRAME, False)                                 # 停嘴
    clock.advance(7.9)
    core.frame(FRAME, False)
    assert core.holder is Holder.OTHER
    clock.advance(0.2)
    assert core.frame(FRAME, False) is not None
    assert core.holder is Holder.NOBODY and core.quiet_releases == 1


def test_new_transcript_keeps_a_quiet_turn_alive():
    """话轮没结束但转写还在出（长句停顿中）：不算安静。"""
    clock = _Clock()
    core = VoiceCore(CoreParams(stale_s=8.0), clock=clock)
    core.transcript("我想问你", final=False)
    clock.advance(6.0)
    core.transcript("我想问你一件事", final=False)            # 同一话轮继续出字
    clock.advance(6.0)
    assert core.frame(FRAME, False) is None                  # 距上一条转写才 6s
    clock.advance(2.5)
    assert core.frame(FRAME, False) is not None


# ── 回声 ────────────────────────────────────────────────────────────────────


def test_echo_is_neither_floor_nor_delivered():
    core = VoiceCore(clock=_Clock())
    _agent_speaking(core)
    for text in ("适合出去走走", "今天天气不错", "适合出去走走。"):
        v = core.transcript(text, final=True)
        assert (v.echo, v.took_floor, v.interrupt) == (True, False, False), text
    assert core.holder is Holder.AGENT                       # 没被打断


def test_echo_in_tail_window_only_if_long_residue():
    clock = _Clock()
    core = VoiceCore(clock=clock)
    _agent_speaking(core)
    core.playback(False)                                     # 播完
    clock.advance(1.0)
    assert core.transcript("今天天气不错", final=True).echo is True
    assert core.transcript("地点", final=True).echo is False  # 短字：更像真人附和
    clock.advance(2.0)                                       # 出了尾巴窗
    assert core.transcript("今天天气不错", final=True).echo is False


def test_text_not_yet_played_is_not_echo_source():
    """下发 ≠ 出声：还没播的段不可能是麦克风收回来的话。"""
    core = VoiceCore(clock=_Clock())
    core.segment_sent(0, TTS_TEXT)                           # 已下发、未起播
    assert core.transcript("适合出去走走", final=False).echo is False


def test_echo_source_keeps_only_recent_started_segments():
    core = VoiceCore(clock=_Clock())
    for i, text in enumerate(("第一句。", "第二句。", "第三句。", "第四句。", "第五句。")):
        core.segment_sent(i, text)
        core.playback(True)
        core.playback(False)
    core.segment_sent(5, "最后一句。")
    core.playback(True)
    # 回声原文只留最近几段：很早以前播过的"第一句"不再被当成回声
    assert core.transcript("第一句", final=True).echo is False
    assert core.transcript("第四句", final=True).echo is True


# ── 小满的发言权 ────────────────────────────────────────────────────────────


def test_agent_keeps_floor_between_segments_and_releases_after_last():
    core = VoiceCore(clock=_Clock())
    core.segment_sent(0, "第一段。")
    core.segment_sent(1, "第二段。")
    core.playback(True)
    core.playback(False)                                     # 第一段播完，第二段待播
    assert core.holder is Holder.AGENT and core.agent_busy
    core.playback(True)
    core.playback(False)                                     # 最后一段播完
    assert core.holder is Holder.NOBODY and not core.agent_busy


def test_playback_start_is_blocked_while_other_holds_floor():
    core = VoiceCore(clock=_Clock())
    core.transcript("我想问一下", final=False)
    core.segment_sent(0, "回复段。")
    r = core.playback(True)
    assert r.blocked is True and core.blocked_starts == 1
    assert core.holder is Holder.OTHER and core.facts.playing is False


def test_stop_voids_pending_segments_without_touching_other_floor():
    core = VoiceCore(clock=_Clock())
    core.segment_sent(0, "第一段。")
    core.playback(True)
    core.transcript("等一下", final=False)                    # 对方打断
    core.segment_sent(1, "第二段。")
    assert core.facts.pending_segments == 1
    core.agent_voided()                                      # 停播走到这里
    assert core.holder is Holder.OTHER and core.facts.pending_segments == 0
    assert not core.agent_busy
    core.playback(False)                                     # 壳的停播上报迟到：无事发生
    assert core.holder is Holder.OTHER


def test_manual_stop_releases_agent_floor():
    core = VoiceCore(clock=_Clock())
    _agent_speaking(core)
    assert core.agent_voided() is not None
    assert core.holder is Holder.NOBODY


# ── 插话失败门 ──────────────────────────────────────────────────────────────


def test_speak_wait_then_yield_when_transcript_arrives():
    """听到声音没出字 → 等；等到字 → 不播。"""
    clock = _Clock()
    core = VoiceCore(clock=clock)
    core.frame(FRAME, True)                                  # 对方开口
    assert core.speak_decision() is speak.Decision.WAIT
    core.transcript("我想问你", final=False)
    assert core.speak_decision() is speak.Decision.YIELD


def test_speak_wait_expires_into_play():
    """等不到字就播：WAIT 不是扣住，到期一定出结论。"""
    clock = _Clock()
    core = VoiceCore(CoreParams(play_wait_s=1.0, heard_grace_s=0.5), clock=clock)
    core.frame(FRAME, True)
    assert core.speak_decision() is speak.Decision.WAIT
    core.frame(FRAME, False)                                 # 停嘴 1.2s，没转出字
    clock.advance(1.2)
    assert core.speak_decision() is speak.Decision.PLAY


def test_wait_for_other_returns_when_other_takes_floor():
    core = VoiceCore(clock=_Clock())
    got = {}

    def _take():
        time.sleep(0.15)
        got["verdict"] = core.transcript("我想问你", final=False)

    t = threading.Thread(target=_take)
    t.start()
    assert core.wait_for_other(2.0) is True                  # 被对方的转写唤醒
    t.join()
    assert got["verdict"].took_floor is True


def test_wait_for_other_times_out():
    core = VoiceCore(clock=_Clock())
    t0 = time.monotonic()
    assert core.wait_for_other(0.1) is False
    assert time.monotonic() - t0 >= 0.1


def test_wait_for_other_is_immediate_when_other_already_holds_floor():
    core = VoiceCore(clock=_Clock())
    core.transcript("我想问一下", final=False)
    t0 = time.monotonic()
    assert core.wait_for_other(5.0) is True
    assert time.monotonic() - t0 < 0.05


# ── 云端流 ──────────────────────────────────────────────────────────────────


def _quiet(core: VoiceCore, clock: _Clock) -> None:
    core.frame(FRAME, True)
    core.frame(FRAME, False)
    clock.advance(20.0)


def test_stream_stays_open_while_reply_in_progress():
    clock = _Clock()
    core = VoiceCore(clock=clock)
    _quiet(core, clock)
    assert core.stream_decision() is stream.Verdict.CLOSE
    core.segment_sent(0, TTS_TEXT)                           # 回复开始下发（待播）
    assert core.stream_decision() is stream.Verdict.KEEP
    core.playback(True)
    clock.advance(40.0)                                      # 长回复播了 40 秒
    assert core.stream_decision() is stream.Verdict.KEEP
    core.playback(False)
    assert core.stream_decision() is stream.Verdict.CLOSE    # 播完本身不是留流的理由


def test_stream_waits_for_transcript_to_settle():
    clock = _Clock()
    core = VoiceCore(clock=clock)
    core.frame(FRAME, True)
    core.frame(FRAME, False)                                 # 停嘴
    clock.advance(9.5)
    core.transcript("我想问一下。", final=True)                # 迟到的成句
    clock.advance(1.5)                                       # 停嘴已 11s
    assert core.stream_decision() is stream.Verdict.KEEP     # 转写 1.5s 前还在出：没收口
    clock.advance(9.0)                                       # 距最后一条转写 10.5s
    assert core.stream_decision() is stream.Verdict.CLOSE


# ── 参数与自检 ──────────────────────────────────────────────────────────────


def test_configure_changes_params_for_every_gate():
    core = VoiceCore(CoreParams(play_wait_s=1.0), clock=_Clock())
    core.frame(FRAME, True)
    assert core.speak_decision() is speak.Decision.WAIT
    core.configure(play_wait_s=0.0, min_chars=5)
    assert core.params.play_wait_s == 0.0
    assert core.speak_decision() is speak.Decision.PLAY
    assert core.transcript("小满在吗", final=False).took_floor is False   # 4 字 < 5


def test_snapshot_exposes_floor_and_facts():
    clock = _Clock()
    core = VoiceCore(clock=clock)
    _agent_speaking(core)
    core.transcript("等一下", final=False)
    snap = core.snapshot()
    assert snap["holder"] == "other" and snap["floor_text"] == "等一下"
    assert snap["playing"] is True and snap["blocked_starts"] == 0
    assert "VoiceCore" in repr(core)


def test_blank_transcript_is_a_no_op():
    core = VoiceCore(clock=_Clock())
    v = core.transcript("   ", final=False)
    assert (v.echo, v.took_floor, v.interrupt) == (False, False, False)
    assert core.facts.since_transcript() is None
