"""发送裁决先于出声（2026-12-12 zhp：发送失败的那句话被念出来了）。

语音回复是逐句提前提交合成的（编排侧 send_message 的参数逐句流出时就提交），
第一句出声早于工具真正执行、也早于发送关卡。10:04:23 实证：一条 46 字回复
三句全部提交合成 → 同一秒发送关卡判「有 1 条新消息未读」拦截 → 音频照播
（seq 115~122），页面上草稿气泡也留着，模型改写后又念了一遍。

一条原则：「说出去的话」和「发出去的消息」过同一道裁决。三件事各归一家：
  1. 裁决只有一个来源（communication）：检测只写一份，执行时的
     check_before_send（带副作用）和出声前的 send_block_reason（只读）共用。
  2. 发声出口（voice_output.speak）在实例唤醒线程上，每一句出声前先问
     send_block_reason：会被拦的一句都不提交。不看唤醒来自哪个平台——被
     飞书消息叫醒、小满用嘴回（10:42 实有）同样是先出声后裁决。
  3. 被拦后的收拾归裁决（_withhold）：草稿气泡收掉；已经念出字的停掉在途
     的其余段、气泡截到已念处、回执里告诉模型念了多少。

两道档位都缺省影子（上线首档：只判不拦、留痕），env 可覆盖：
  ASR_SEND_VERDICT_BEFORE_SPEECH  出声前裁决 off/shadow/on
  ASR_OTHER_SPEAKING_GATE         关卡三（对方还在说话）off/shadow/on
预判只会扣住执行时真会拦的——关卡三在影子档时，出声前裁决即使转正也只能
留痕（预判结果 enforced=False），否则会出「没念出声、却照常发出去」的错位。
"""
from __future__ import annotations

import logging

import pytest

import infrastructure.perception.voice_output as vo
import infrastructure.perception.web_voice as wv
from domain.lifecycle import communication, events
from domain.lifecycle.communication import check_before_send, send_block_reason

OUTLET_MODE = "ASR_SEND_VERDICT_BEFORE_SPEECH"
GATE3_MODE = "ASR_OTHER_SPEAKING_GATE"


# ---------------------------------------------------------------------------
# 公共桩
# ---------------------------------------------------------------------------


@pytest.fixture
def modes_on(monkeypatch):
    """两道档位都转正。缺省是影子（只留痕）——要验「真拦 / 真扣」的用例带上它。"""
    monkeypatch.setenv(OUTLET_MODE, "on")
    monkeypatch.setenv(GATE3_MODE, "on")


@pytest.fixture
def voice_thread(monkeypatch):
    """当前线程=实例的一次唤醒，且唤醒事件来自语音（执行时裁决的旧推断认它）。"""
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_wake_reason",
                        lambda: "perception_signal")
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: "voice")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: "iid-v")


@pytest.fixture
def feishu_wake_thread(monkeypatch):
    """被飞书消息叫醒的一次唤醒：小满若用嘴回，同样是先出声后裁决。"""
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_wake_reason",
                        lambda: "message")
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: "feishu")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: "iid-v")


@pytest.fixture
def floor_free(monkeypatch):
    """会话侧：对方没拿着发言权（关卡三放行）。"""
    monkeypatch.setattr(wv, "voice_session_snapshot",
                        lambda iid: {"other_holds_floor": False})


@pytest.fixture
def floor_held(monkeypatch):
    """会话侧：对方拿着发言权（这一轮有转写、没提交）。"""
    monkeypatch.setattr(wv, "voice_session_snapshot",
                        lambda iid: {"other_holds_floor": True})


@pytest.fixture
def events_bus(monkeypatch):
    """事件源可控：state["events"]=到期未消费事件；state["signalled"]=内存信号池。
    任何消费动作都会让测试失败——预判必须是只读的。"""
    state = {"events": [], "signalled": [], "pops": []}

    def _pop(limit=50, fresh_only=False, *, quiet=False):
        state["pops"].append({"limit": limit, "quiet": quiet})
        return list(state["events"])

    def _must_not_consume(*a, **k):
        raise AssertionError("只读预判/未拦截路径不该消费事件")

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", _pop)
    monkeypatch.setattr("domain.lifecycle.session_events.peek_signalled_events",
                        lambda: list(state["signalled"]))
    monkeypatch.setattr("domain.lifecycle.events.consume_event", _must_not_consume)
    return state


def _unread(n: int = 1) -> list[dict]:
    return [{"event_id": 100 + i, "kind": "message",
             "payload": {"text": f"新到的第{i + 1}句", "sender_name": "zhp"}}
            for i in range(n)]


@pytest.fixture
def speak_sink(monkeypatch):
    """让 speak 走到「扬声器开关」就返回：record 记下了=裁决已放行。"""
    record: list[str] = []
    monkeypatch.setattr(vo, "_record_played_text", record.append)
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: False)
    return record


def _lines(caplog, text: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if text in r.getMessage()]


# ---------------------------------------------------------------------------
# 1. 发声出口：每一句出声前先问裁决
# ---------------------------------------------------------------------------


def test_speak_withheld_when_send_would_be_blocked(voice_thread, modes_on, speak_sink, monkeypatch):
    monkeypatch.setattr(communication, "send_block_reason",
                        lambda **kw: {"gate": "unread", "unread": 1, "enforced": True})
    assert vo.speak("这句话发不出去。") is False
    assert speak_sink == []   # 没登记播放=没往合成提交


def test_speak_goes_on_when_verdict_is_clear(voice_thread, modes_on, speak_sink, monkeypatch):
    monkeypatch.setattr(communication, "send_block_reason", lambda **kw: None)
    assert vo.speak("这句话发得出去。") is True   # 扬声器关=只发文字，调用方 sent 语义不变
    assert speak_sink == ["这句话发得出去。"]


def test_speak_verdict_failure_fails_open(voice_thread, modes_on, speak_sink, monkeypatch):
    def _boom(**kw):
        raise RuntimeError("裁决自己坏了")

    monkeypatch.setattr(communication, "send_block_reason", _boom)
    assert vo.speak("裁决坏了也不哑火。") is True
    assert len(speak_sink) == 1


def test_speak_does_not_ask_verdict_off_the_wake_thread(speak_sink, monkeypatch):
    """master 侧的提示语（声纹录制等）和跨进程提交的执行端：出声不排在裁决前面。"""
    asked: list = []
    monkeypatch.setattr(vo, "_send_verdict_pending", lambda: False)
    monkeypatch.setattr(communication, "send_block_reason",
                        lambda **kw: asked.append(kw) or {"gate": "unread", "unread": 1})
    assert vo.speak("声纹录的提示语。", instance_id="iid-v") is True
    assert asked == []


@pytest.mark.parametrize("reason,platform,expected", [
    ("perception_signal", "voice", True),
    ("message", "feishu", True),      # 被飞书叫醒却用嘴回：同样先出声后裁决
    ("timer", "", True),              # 不问唤醒来自哪个平台
    ("", "voice", False),             # 不在唤醒里：master 侧提示语、跨进程执行端
])
def test_which_threads_ask_before_speaking(monkeypatch, reason, platform, expected):
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_wake_reason",
                        lambda: reason)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: platform)
    assert vo._send_verdict_pending() is expected


def test_shadow_by_default_speaks_on_and_leaves_a_trace(voice_thread, floor_free, events_bus,
                                                        speak_sink, caplog):
    """缺省影子：会被拦的句子照念，只留一行痕（痕里只有关卡名和字数）。"""
    events_bus["events"] = _unread(1)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        assert vo.speak("这句其实发不出去，影子档照念。") is True
    assert speak_sink == ["这句其实发不出去，影子档照念。"]
    trace = _lines(caplog, "would be withheld")
    assert len(trace) == 1 and trace[0].startswith("[shadow] ") and "(unread)" in trace[0]
    assert "影子档照念" not in trace[0]      # 痕里只有关卡名和字数，不带这句话


def test_clear_verdict_leaves_a_trace_in_shadow(voice_thread, floor_free, events_bus,
                                                speak_sink, caplog):
    """影子期要能分清「没问」和「问了、判放行」。"""
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        assert vo.speak("这句发得出去。") is True
    assert len(_lines(caplog, "[shadow] pre-speech send verdict clear")) == 1


def test_off_mode_never_asks(voice_thread, speak_sink, monkeypatch):
    monkeypatch.setenv(OUTLET_MODE, "off")

    def _must_not_ask(**kw):
        raise AssertionError("off 档不该问裁决")

    monkeypatch.setattr(communication, "send_block_reason", _must_not_ask)
    assert vo.speak("off 档不问。") is True
    assert len(speak_sink) == 1


def test_illegal_mode_falls_back_to_the_default(voice_thread, floor_free, events_bus,
                                                speak_sink, monkeypatch, caplog):
    monkeypatch.setenv(OUTLET_MODE, "yep")
    events_bus["events"] = _unread(1)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        assert vo.speak("非法档位按缺省档。") is True   # 缺省=影子=照念
    assert len(_lines(caplog, "[shadow] voice would be withheld")) == 1


def test_spoken_reply_to_a_feishu_wake_is_asked_too(feishu_wake_thread, modes_on, floor_free,
                                                    events_bus, speak_sink):
    """10:42 实有：飞书消息叫醒，小满用嘴回——嘴同样跑在裁决前面。"""
    events_bus["events"] = _unread(1)
    assert vo.speak("对着本人说的这句先不念。") is False
    events_bus["events"] = []
    assert vo.speak("现在可以念了。") is True


# ---------------------------------------------------------------------------
# 1b. 两道档位正交：出声口只扣执行时真会拦的
# ---------------------------------------------------------------------------


def test_shadow_gate_is_never_acted_on_even_if_the_outlet_is_on(voice_thread, floor_held,
                                                                events_bus, speak_sink,
                                                                monkeypatch, caplog):
    """关卡三在影子档：执行时只留痕，出声口转正了也只能留痕——否则就是
    「没念出声、却照常发出去」。"""
    monkeypatch.setenv(OUTLET_MODE, "on")
    monkeypatch.setenv(GATE3_MODE, "shadow")
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        assert vo.speak("对方还在说，但关卡三只是影子。") is True
    assert len(speak_sink) == 1
    trace = _lines(caplog, "would be withheld")
    assert len(trace) == 1 and "(other_speaking)" in trace[0]


def test_shadow_gate_does_not_mask_a_gate_that_is_enforced(voice_thread, floor_held, events_bus,
                                                           speak_sink, monkeypatch):
    """关卡三影子、同时有未读：未读关卡执行时真拦，出声口照扣。"""
    monkeypatch.setenv(OUTLET_MODE, "on")
    monkeypatch.setenv(GATE3_MODE, "shadow")
    events_bus["events"] = _unread(1)
    assert vo.speak("有未读，这句不念。") is False
    assert speak_sink == []


def test_preview_names_the_enforced_gate_over_the_shadow_one(voice_thread, floor_held, events_bus,
                                                             monkeypatch):
    monkeypatch.setenv(GATE3_MODE, "shadow")
    events_bus["events"] = _unread(1)
    assert send_block_reason() == {"gate": "unread", "unread": 1, "enforced": True}


# ---------------------------------------------------------------------------
# 2. 裁决预判：只读，且与执行时关卡同一套检测
# ---------------------------------------------------------------------------


def test_precheck_reports_unread_without_consuming(voice_thread, floor_free, events_bus):
    events_bus["events"] = _unread(2)
    assert send_block_reason() == {"gate": "unread", "unread": 2, "enforced": True}
    assert events_bus["pops"] == [{"limit": 20, "quiet": True}]   # 预判不记 POP_DUE 噪音行


def test_precheck_clear_when_nothing_pending(voice_thread, floor_free, events_bus):
    assert send_block_reason() is None


def test_precheck_takes_the_signalled_pool_into_account(voice_thread, floor_free, events_bus):
    events_bus["signalled"] = [{"event_id": 9, "kind": "group_message", "display_name": "群消息",
                                "payload": {"text": "群里新消息"}}]
    assert send_block_reason() == {"gate": "unread", "unread": 1, "enforced": True}


def test_precheck_checks_the_floor_before_the_event_queue(voice_thread, modes_on, floor_held,
                                                          events_bus):
    """关卡三排在最前：对方话没说完时不去动事件队列（此刻无事件可消费）。"""
    assert send_block_reason() == {"gate": "other_speaking", "unread": 0, "enforced": True}
    assert events_bus["pops"] == []


def test_precheck_does_not_care_which_platform_woke_the_instance(feishu_wake_thread, modes_on,
                                                                 floor_held, events_bus):
    """问预判的只会是出声口：经过那里的都是用嘴说的话。"""
    assert send_block_reason() == {"gate": "other_speaking", "unread": 0, "enforced": True}


def test_precheck_marks_the_shadow_gate_as_not_enforced(voice_thread, monkeypatch, floor_held,
                                                        events_bus):
    monkeypatch.setenv(GATE3_MODE, "shadow")
    assert send_block_reason() == {"gate": "other_speaking", "unread": 0, "enforced": False}


def test_precheck_skips_the_floor_gate_when_off(voice_thread, monkeypatch, events_bus):
    monkeypatch.setenv(GATE3_MODE, "off")

    def _must_not_ask():
        raise AssertionError("off 档不该问发言权")

    monkeypatch.setattr(communication, "_other_holds_floor", _must_not_ask)
    assert send_block_reason() is None
    assert events_bus["pops"] == [{"limit": 20, "quiet": True}]   # 后面的关卡照问


def test_precheck_channel_gate_only_when_target_known(voice_thread, floor_free, events_bus, monkeypatch):
    monkeypatch.setattr(communication, "_channel_unviewed",
                        lambda target, session_id="": "通道的近期流水")
    assert send_block_reason() is None                          # 目标还不知道
    assert send_block_reason(target_chat_id="oc_x") == {
        "gate": "channel_unviewed", "unread": 0, "enforced": True}


def test_precheck_does_not_mark_the_channel_viewed(voice_thread, floor_free, events_bus, monkeypatch):
    marked: list = []
    monkeypatch.setattr("domain.lifecycle.channel_views.has_viewed_channel",
                        lambda target, session_id="": False)
    monkeypatch.setattr("domain.lifecycle.channel_views.mark_channel_viewed",
                        lambda target, session_id="": marked.append(target))
    monkeypatch.setattr(communication, "_build_recent_chat_log",
                        lambda chat_id="": "近期流水")
    assert send_block_reason(target_chat_id="oc_x")["gate"] == "channel_unviewed"
    assert marked == []   # 登记是执行时关卡的事


def test_precheck_fails_open_when_a_gate_breaks(voice_thread, modes_on, events_bus, monkeypatch):
    def _boom():
        raise RuntimeError("事件库打不开")

    monkeypatch.setattr(communication, "_other_holds_floor", _boom)
    assert send_block_reason() is None


def test_precheck_and_real_gate_agree_on_the_same_events(voice_thread, modes_on, floor_free,
                                                         events_bus):
    """同一份事件：预判说会拦，执行时关卡确实拦，且拦的是同一批。"""
    events_bus["events"] = _unread(1)
    assert send_block_reason()["gate"] == "unread"
    block = check_before_send("回复", session_id="")   # 不带 session_id=不消费
    assert block is not None and block["sent"] is False
    assert "有 1 条新消息未读" in block["result_summary"]
    assert len(events_bus["events"]) == 1


def test_pop_due_events_quiet_skips_the_log_line(monkeypatch, caplog):
    monkeypatch.setattr(events, "_get_instance_channel", lambda: "instance:x")
    monkeypatch.setattr(events._event_bus, "pop_due_events",
                        lambda **kw: [{"event_id": 1, "kind": "message"}])
    with caplog.at_level(logging.INFO, logger="domain.lifecycle.events"):
        events.pop_due_events(limit=20, quiet=True)
        assert caplog.text == ""
        events.pop_due_events(limit=20)
        assert "POP_DUE" in caplog.text and "returned=1" in caplog.text


# ---------------------------------------------------------------------------
# 3. 出口 + 真裁决走一遍：新消息到了 → 这一句不出声；处理完 → 照常出声
# ---------------------------------------------------------------------------


def test_exit_gate_end_to_end_with_the_real_verdict(voice_thread, modes_on, floor_free, events_bus,
                                                    speak_sink):
    events_bus["events"] = _unread(1)
    assert vo.speak("对方又说话了，这句不该念。") is False
    assert speak_sink == []
    events_bus["events"] = []   # 新消息被处理掉了
    assert vo.speak("现在可以念了。") is True
    assert speak_sink == ["现在可以念了。"]


def test_exit_gate_holds_a_reply_while_the_other_is_speaking(voice_thread, modes_on, floor_held,
                                                             events_bus, speak_sink):
    """对方这一轮没说完：对着对方耳朵说的话先不念（与播报收货门同一个判定来源）。"""
    assert vo.speak("对方还在说，这句先不念。") is False
    assert speak_sink == []


# ---------------------------------------------------------------------------
# 4. 被拦后的收拾：草稿气泡收掉；念出过字的停掉在途的段并如实回执
# ---------------------------------------------------------------------------


@pytest.fixture
def settle_sink(monkeypatch):
    calls: list = []
    monkeypatch.setattr(wv, "notify_reply_discard",
                        lambda iid, heard="": calls.append(("discard", iid, heard)))
    monkeypatch.setattr(wv, "voice_stop_playback",
                        lambda iid: calls.append(("stop", iid)) or True)
    return calls


def test_withheld_reply_discards_the_draft_bubble(voice_thread, modes_on, floor_free, events_bus,
                                                  settle_sink):
    """一个字没念（常态）：只收草稿气泡，不停播，回执文案不动。"""
    events_bus["events"] = _unread(1)
    block = check_before_send("没发出去的回复。", session_id="")
    assert block is not None
    assert settle_sink == [("discard", "iid-v", "")]
    assert "已经开始念" not in block["result_summary"]


def test_partly_spoken_reply_is_stopped_and_reported(voice_thread, modes_on, floor_free, events_bus,
                                                     settle_sink, monkeypatch):
    """预判放行后、执行前又来了新消息：念出的不撤，在途的停掉，气泡截到已念处。"""
    events_bus["events"] = _unread(1)
    text = "已经念出去的这句。还没念的那句。"
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_voice_prespeak_offset",
                        lambda: len("已经念出去的这句。"))
    block = check_before_send(text, session_id="")
    assert block is not None
    # 顺序要紧：先改气泡、后停播（停播事件会让页面把当前气泡封口）
    assert settle_sink == [("discard", "iid-v", "已经念出去的这句。"), ("stop", "iid-v")]
    assert f"前 {len('已经念出去的这句。')} 个字已经开始念了" in block["result_summary"]
    assert block["result_summary"].startswith("我的消息发送失败了")


def test_floor_block_also_settles(voice_thread, modes_on, floor_held, events_bus, settle_sink):
    block = check_before_send("对方还在说。", session_id="")
    assert block is not None and settle_sink == [("discard", "iid-v", "")]


def test_nothing_to_settle_off_the_voice_platform(monkeypatch, modes_on, floor_free, events_bus,
                                                  settle_sink):
    """别的平台的发送：既不出声也没有草稿气泡，被拦就只是被拦。"""
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_wake_reason",
                        lambda: "message")
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: "feishu")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: "iid-v")
    events_bus["events"] = _unread(1)
    assert check_before_send("飞书回复", session_id="") is not None
    assert settle_sink == []


def test_passed_send_settles_nothing(voice_thread, modes_on, floor_free, events_bus, settle_sink):
    assert check_before_send("发得出去的回复。", session_id="") is None
    assert settle_sink == []


def test_settle_failure_does_not_lose_the_block(voice_thread, modes_on, floor_free, events_bus,
                                                 monkeypatch):
    events_bus["events"] = _unread(1)

    def _boom(iid, heard=""):
        raise RuntimeError("页面事件推不出去")

    monkeypatch.setattr(wv, "notify_reply_discard", _boom)
    block = check_before_send("没发出去的回复。", session_id="")
    assert block is not None and block["sent"] is False


# ---------------------------------------------------------------------------
# 5. 「是不是用嘴说的回复」：给了通道按通道判，没给沿用旧推断
# ---------------------------------------------------------------------------


def test_channel_argument_decides_voice_reply_whatever_woke_the_instance(
        feishu_wake_thread, modes_on, floor_held, events_bus, settle_sink):
    """被飞书消息叫醒、小满用嘴回：调用方给了通道，关卡三照管、被拦也收拾。"""
    block = check_before_send("对着本人说的这句。", channel="customer:zhp_voice")
    assert block is not None and block["sent"] is False
    assert settle_sink == [("discard", "iid-v", "")]


def test_channel_argument_does_not_turn_a_window_send_into_a_voice_reply(
        feishu_wake_thread, modes_on, floor_held, events_bus, settle_sink):
    """发到飞书 / 内部群的话不跟对方抢话，哪怕唤醒来自语音也不归关卡三管。"""
    to_feishu = check_before_send("方案我发你飞书。", target_chat_id="ou_x",
                                  channel="feishu:dm:ou_x")
    group = check_before_send("群里的事。", target_chat_id="g1", channel="app:group:g1")
    assert to_feishu is None and group is None
    assert settle_sink == []


def test_without_channel_the_old_inference_still_applies(feishu_wake_thread, modes_on, floor_held,
                                                         events_bus, settle_sink):
    """没给通道（调用方还没接 channel 参数）：沿用旧推断——飞书叫醒的不算语音回复。"""
    assert check_before_send("对着本人说的这句。") is None
    assert settle_sink == []


# ---------------------------------------------------------------------------
# 6. 关卡三的档位（执行时）
# ---------------------------------------------------------------------------


def test_gate_is_shadow_by_default(voice_thread, no_unread_bus, floor_held, settle_sink,
                                   monkeypatch, caplog):
    """缺省影子：判据刚换成跨进程问得到，先只留痕——不拦、不收拾。"""
    monkeypatch.delenv(GATE3_MODE, raising=False)
    with caplog.at_level(logging.INFO, logger="domain.lifecycle.communication"):
        assert check_before_send("对方还在说。", session_id="") is None
    trace = _lines(caplog, "[shadow] send would be blocked")
    assert len(trace) == 1 and "other holds the floor" in trace[0]
    assert "对方还在说" not in caplog.text        # 痕里不带回执内容
    assert settle_sink == []


def test_gate_off_does_not_even_ask_the_floor(voice_thread, no_unread_bus, monkeypatch):
    monkeypatch.setenv(GATE3_MODE, "off")

    def _must_not_ask():
        raise AssertionError("off 档不该问发言权")

    monkeypatch.setattr(communication, "_other_holds_floor", _must_not_ask)
    assert check_before_send("对方还在说。", session_id="") is None


def test_gate_mode_lookup(voice_thread, monkeypatch):
    monkeypatch.delenv(GATE3_MODE, raising=False)
    assert communication._other_speaking_gate_mode() == "shadow"        # 缺省
    monkeypatch.setenv(GATE3_MODE, " ON ")
    assert communication._other_speaking_gate_mode() == "on"
    monkeypatch.setenv(GATE3_MODE, "maybe")
    assert communication._other_speaking_gate_mode() == "shadow"        # 非法值回落


def test_gate_mode_unreadable_falls_back_instead_of_disabling_the_gate(voice_thread, monkeypatch):
    """档位读不出来（settings 缺失）按缺省档——不能让整道发送关卡跟着失效。"""
    monkeypatch.setattr(communication.os, "getenv",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("环境读不了")))
    assert communication._other_speaking_gate_mode() == "shadow"


@pytest.fixture
def no_unread_bus(monkeypatch):
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda **kw: [])
    monkeypatch.setattr("domain.lifecycle.session_events.peek_signalled_events", lambda: [])
