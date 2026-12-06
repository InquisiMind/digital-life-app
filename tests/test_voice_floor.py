"""发言权与三道门的纯函数（2026-12-06 语音栈重构 B3）——行为定义逐条钉住。

对应 zhp 拍板的行为定义：
  发言权     对方拿到 = 转写得出字（满 3 字，或不满字数但含关键词）；VAD 不算。
             对方放开 = 这句话提交之后。小满拿到 = 壳上报起播；放开 = 最后一段播完。
  插话失败门 小满要开口时发言权在对方 → 不播；只听到声音没出字 → 最多等一会再判。
  打断门     小满拿着发言权时对方拿到 → 停。喊停零门槛。一个话轮只停一次。
  回声       与正在播 / 刚播完的文案逐字重合 = 既不算发言权，也不交付。
  云端流     回复进行中不关流；关流 = 无待播无在播 + 对方静默 + 转写收口。

这些门不认识会话、播放器、时钟：只吃事实出判决。换音色、语速、音量都
不在这层出现——所以它们变了，这里的判定不可能变。
"""
from __future__ import annotations

import pytest

from infrastructure.perception.voice.floor import Floor, FloorParams, Handover, Holder, qualifies
from infrastructure.perception.voice.gates import echo, interrupt, speak, stream

TTS_TEXT = "今天天气不错，适合出去走走。"
PARAMS = FloorParams(keywords=("小满",))


# ── 对方什么时候拿到发言权 ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我想问你", True),          # 满 3 字
        ("我想", False),             # 2 字：还在开口
        ("嗯", False),               # 附和不是拿发言权
        ("停", True),                # 不满字数但是喊停指令（内建，不靠配置）
        ("闭嘴", True),
        ("小满", True),              # 不满字数但点名（额外关键词）
        ("停。", True),              # 标点不算字
        ("", False),
        ("。。", False),
    ],
)
def test_other_qualifies_by_chars_or_keyword(text, expected):
    assert qualifies(text, PARAMS) is expected


def test_stop_command_counts_without_any_configured_keywords():
    """喊停词内建：核心单独用（没配关键词）也认得"停"。"""
    assert qualifies("停", FloorParams()) is True
    assert qualifies("先停一下", FloorParams()) is True


def test_keyword_list_is_the_only_way_short_speech_counts():
    """关键词表之外，短词一律不算——「好」没放进去（附和不是抢话）。"""
    assert qualifies("好", PARAMS) is False
    assert qualifies("好的", FloorParams()) is False        # 没有关键词表：只看字数


# ── 发言权状态机 ────────────────────────────────────────────────────────────


def test_other_takes_floor_once_per_turn_and_releases_on_submission():
    floor = Floor()
    assert floor.holder is Holder.NOBODY
    h = floor.other_spoke("我想问", at=10.0)
    assert h == Handover(Holder.OTHER, Holder.NOBODY, 10.0, "我想问")
    # 同一话轮继续出字：不换人
    assert floor.other_spoke("我想问你今天", at=10.3) is None
    assert floor.holder is Holder.OTHER
    assert floor.other_done(at=11.0) == Handover(Holder.NOBODY, Holder.OTHER, 11.0)
    assert floor.holder is Holder.NOBODY and floor.current_text == ""


def test_taking_floor_from_agent_is_a_handover():
    """小满正在说，对方得出字 = 发言权从小满手里拿走（这就是打断）。"""
    floor = Floor()
    floor.agent_started(at=10.0, text=TTS_TEXT)
    h = floor.other_spoke("等一下", at=10.8)
    assert h is not None and h.prev is Holder.AGENT and h.holder is Holder.OTHER
    assert floor.holder is Holder.OTHER


def test_agent_takes_floor_at_start_and_keeps_it_between_segments():
    floor = Floor()
    assert floor.agent_started(at=10.0, text="第一段。") == Handover(
        Holder.AGENT, Holder.NOBODY, 10.0, "第一段。")
    assert floor.holder is Holder.AGENT
    # 一段播完但后面还有待播的段：同一轮发言继续，段间不换人
    assert floor.agent_segment_ended(at=12.0, has_pending=True) is None
    assert floor.holder is Holder.AGENT
    assert floor.agent_started(at=12.4, text="第二段。") is not None
    assert floor.agent_segment_ended(at=15.0, has_pending=False) == Handover(
        Holder.NOBODY, Holder.AGENT, 15.0)
    assert floor.holder is Holder.NOBODY


def test_playback_start_is_blocked_while_other_holds_floor():
    floor = Floor()
    floor.other_spoke("我想问一下", at=10.0)
    assert floor.agent_started(at=10.2, text="回复段") is None
    assert floor.holder is Holder.OTHER                 # 状态不变：这一播被挡


def test_void_only_takes_the_agent_floor():
    """停播收回的是小满的发言权。打断的顺序是"对方先拿到发言权 → 再停播"，
    所以停播走到这里时发言权已经在对方手里——不能顺手放开。"""
    floor = Floor()
    floor.agent_started(at=10.0, text="第一段。")
    assert floor.agent_voided(at=10.5) == Handover(Holder.NOBODY, Holder.AGENT, 10.5)

    floor.other_spoke("等一下", at=11.0)
    floor.agent_started(at=11.2, text="被挡的段")
    assert floor.agent_voided(at=11.3) is None
    assert floor.holder is Holder.OTHER

    assert Floor().agent_voided(at=0.0) is None          # 没人拿着：无事发生


def test_stale_turn_is_released_only_after_quiet():
    """话轮迟迟不出队的兜底：没人声、没新转写满 stale_s 秒才收回。"""
    floor = Floor()
    floor.other_spoke("我想问一下", at=10.0)
    assert floor.other_went_quiet(at=15.0, voice_active=False, quiet_s=5.0, stale_s=8.0) is None
    assert floor.other_went_quiet(at=15.0, voice_active=True, quiet_s=0.0, stale_s=8.0) is None
    #   ↑ 对方还在说：等多久都不收回
    assert floor.other_went_quiet(at=18.0, voice_active=False, quiet_s=8.0, stale_s=8.0) is not None
    assert floor.holder is Holder.NOBODY


def test_went_quiet_ignores_other_holders():
    floor = Floor()
    assert floor.other_went_quiet(at=99.0, voice_active=False, quiet_s=99.0, stale_s=8.0) is None
    floor.agent_started(at=1.0, text="段")
    assert floor.other_went_quiet(at=99.0, voice_active=False, quiet_s=99.0, stale_s=8.0) is None
    assert floor.holder is Holder.AGENT


# ── 回声 ────────────────────────────────────────────────────────────────────


def test_echo_while_playing_verbatim_residue_even_one_char():
    assert echo.is_echo("适合出去走走", TTS_TEXT, playing=True, since_playback_end=None)
    assert echo.is_echo("地点", "会议地点在三楼", playing=True, since_playback_end=None)
    assert not echo.is_echo("我想问一下", TTS_TEXT, playing=True, since_playback_end=None)


def test_echo_mixed_with_real_speech_is_speech():
    """转写把回声和真话连在一起（「…走走我想问你」）= 真人在说，不是回声。"""
    assert not echo.is_echo("适合出去走走我想问你", TTS_TEXT, playing=True,
                            since_playback_end=None)


def test_echo_tail_after_playback_needs_six_chars():
    """刚播完：短字更可能是真人在附和，≥6 字的原文残段才算回声。"""
    assert echo.is_echo("今天天气不错", TTS_TEXT, playing=False, since_playback_end=1.0)
    assert not echo.is_echo("地点", "会议地点在三楼", playing=False, since_playback_end=0.5)
    assert not echo.is_echo("我想问一下", TTS_TEXT, playing=False, since_playback_end=0.5)


def test_no_echo_window_after_tail():
    assert not echo.is_echo("今天天气不错", TTS_TEXT, playing=False, since_playback_end=2.6)
    assert not echo.is_echo("适合出去走走", TTS_TEXT, playing=False, since_playback_end=None)
    assert not echo.is_echo("", TTS_TEXT, playing=True, since_playback_end=None)


# ── 打断门 ──────────────────────────────────────────────────────────────────


def test_interrupt_requires_taking_the_floor_from_the_agent():
    """小满没在说时对方开口 = 正常说话，不是打断。"""
    assert interrupt.decide("我想问一下", floor_taken=True, from_agent=False) == \
        interrupt.Verdict(False, "no-floor")
    assert interrupt.decide("我想问一下", floor_taken=True, from_agent=True) == \
        interrupt.Verdict(True, "floor")


def test_interrupt_happens_only_when_the_floor_is_taken():
    """同一话轮的后续转写、回声、不够字：发言权没换人，不打断。"""
    assert interrupt.decide("我想问一下", floor_taken=False, from_agent=False).interrupt is False
    # 回声被转写回来的"停一下"也不算喊停：floor_taken=False 排在最前
    assert interrupt.decide("停一下", floor_taken=False, from_agent=False) == \
        interrupt.Verdict(False, "no-floor")


def test_stop_command_has_zero_threshold():
    """喊停不看小满在不在说（没在播时停是无害 no-op，但在飞的生成本该停）。"""
    assert interrupt.decide("停", floor_taken=True, from_agent=False) == \
        interrupt.Verdict(True, "stop-command")
    assert interrupt.decide("闭嘴", floor_taken=True, from_agent=False).interrupt is True


# ── 插话失败门 ──────────────────────────────────────────────────────────────


def test_speak_gate_yield_when_other_holds_floor():
    assert speak.decide(holder=Holder.OTHER, voice_active=False, since_voice_end=5.0,
                        wait_s=1.0, heard_grace_s=0.5) is speak.Decision.YIELD


def test_speak_gate_play_when_agent_holds_floor():
    """小满自己的话轮在继续：后续段照播，哪怕麦克风里有声音。"""
    assert speak.decide(holder=Holder.AGENT, voice_active=True, since_voice_end=None,
                        wait_s=1.0, heard_grace_s=0.5) is speak.Decision.PLAY


@pytest.mark.parametrize(
    ("voice_active", "since_voice_end", "wait_s", "expected"),
    [
        (True, None, 1.0, speak.Decision.WAIT),     # 听到声音没出字：等一会
        (False, 0.3, 1.0, speak.Decision.WAIT),     # 刚停嘴 0.3s：转写可能还在路上
        (False, 2.0, 1.0, speak.Decision.PLAY),     # 早停嘴了：直接播
        (False, None, 1.0, speak.Decision.PLAY),    # 从来没声音：直接播
        (True, None, 0.0, speak.Decision.PLAY),     # 关掉起播等待：听到声音也播
    ],
)
def test_speak_gate_nobody_holds_floor(voice_active, since_voice_end, wait_s, expected):
    assert speak.decide(holder=Holder.NOBODY, voice_active=voice_active,
                        since_voice_end=since_voice_end, wait_s=wait_s,
                        heard_grace_s=0.5) is expected


# ── 云端流开合门 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("busy", "voice", "since_voice", "since_text", "expected"),
    [
        (True, False, 30.0, 30.0, stream.Verdict.KEEP),     # 有待播/在播的段：不关
        (False, True, None, 0.0, stream.Verdict.KEEP),      # 对方在说：不关
        (False, False, 12.0, 3.0, stream.Verdict.KEEP),     # 转写没收口：不关
        (False, False, 3.0, 12.0, stream.Verdict.KEEP),     # 对方没静默满：不关
        (False, False, 10.0, 10.0, stream.Verdict.CLOSE),   # 四件事同时成立
        (False, False, None, None, stream.Verdict.CLOSE),   # 从来没动静：早已安静
    ],
)
def test_stream_gate(busy, voice, since_voice, since_text, expected):
    assert stream.decide(agent_busy=busy, voice_active=voice, since_voice_end=since_voice,
                         since_transcript=since_text, idle_s=10.0) is expected
