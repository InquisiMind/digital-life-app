"""发送拦截关卡三契约（2026-12-01 zhp；判据 2026-12-12 换成发言权）：
对方这一轮话还没说完 → 拦下发送。

真空期问题：话还没落成事件时，未读闸（关卡一）无事件可看、preempt 无
事件可抢，模型在飞调用完成 → express 照常发 → 过时回复落库。关卡三堵住
这个窗口：拦截但不消费（此刻无事件可消费），等 TA 说完的投递自动唤醒后
重组织。

判据=语音会话的发言权模型（对方拿着发言权=这一轮有转写、没提交），与播报
收货门同一个判定——「发得出去却播不出来」在这里就拦住。

改前（2026-12-12）：判据是 asr_active，且只问进程内的会话。小满的脑子跑在
实例进程里、会话在 master，进程内永远问不到——这道关卡从上线起一次都没
触发过（12-03~12-12 实例日志 1326 次发送、0 次拦截）。10:08:57 一条 302 字
回复在对方说话中途发了出去，15 段全部被收货门让位、一个字没出声，账上却
记成「已说」。

档位（2026-12-12）：off / shadow / on，缺省影子（env ASR_OTHER_SPEAKING_GATE）。
判据换成跨进程问得到之后这道关卡才开始真触发，先只留痕。本文件里验「真拦」
的用例带 gate_on 夹具；档位本身的行为在 test_send_verdict_before_speech.py。
"""
from __future__ import annotations

import pytest

import infrastructure.perception.web_voice as wv
from domain.lifecycle.communication import check_before_send, send_block_reason


@pytest.fixture
def gate_on(monkeypatch):
    """关卡三转正（缺省影子=只留痕）。"""
    monkeypatch.setenv("ASR_OTHER_SPEAKING_GATE", "on")


@pytest.fixture
def voice_env(monkeypatch):
    """桩掉「问会话」这一个口：关卡只认它拿到的快照。返回状态字典。
    当前线程=语音唤醒的回复线程（调用方没给通道时，关卡按这个旧推断认出
    语音回复）。"""
    state: dict = {"snapshot": None, "raise": False}

    def _snapshot(iid: str):
        if state["raise"]:
            raise RuntimeError("master 没应答")
        return state["snapshot"]

    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: "iid-g")
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: "voice")
    monkeypatch.setattr(wv, "voice_session_snapshot", _snapshot)
    return state


@pytest.fixture
def no_unread(monkeypatch):
    """关卡一始终放行，专注测关卡三。"""
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda **kw: [])
    monkeypatch.setattr(
        "domain.lifecycle.session_events.peek_signalled_events", lambda: [],
    )


def test_other_holds_floor_blocks_send(voice_env, gate_on, no_unread):
    voice_env["snapshot"] = {"other_holds_floor": True}
    block = check_before_send("你好", session_id="s1")
    assert block is not None
    assert block["sent"] is False
    assert "转写" in block["result_summary"]
    # 指导语义：等自动唤醒，不是 rest 计时
    assert "自动送达" in block["result_summary"]
    assert "rest" in block["result_summary"]


def test_other_holds_floor_blocks_before_looking_for_unread(voice_env, gate_on, monkeypatch):
    """关卡三排在最前：对方话没说完时不去动事件队列（此刻无事件可消费）。"""
    voice_env["snapshot"] = {"other_holds_floor": True}

    def _must_not_pop(**kw):
        raise AssertionError("关卡三命中后不该再查未读")

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", _must_not_pop)
    assert check_before_send("你好", session_id="s1") is not None


def test_floor_free_allows_send(voice_env, no_unread):
    voice_env["snapshot"] = {"other_holds_floor": False}
    assert check_before_send("你好", session_id="s1") is None


def test_asr_active_alone_does_not_block(voice_env, no_unread):
    """只听见了声音不算：asr_active 在对方停嘴后还亮 1.5 秒，拿它拦发送会把
    对方刚说完那句的回复误拦掉（幽灵噪声更不该叫小满哑火）。"""
    voice_env["snapshot"] = {"asr_active": True, "is_done": False}
    assert check_before_send("你好", session_id="s1") is None


def test_no_voice_session_allows_send(voice_env, no_unread):
    voice_env["snapshot"] = None
    assert check_before_send("你好", session_id="s1") is None


def test_session_unreachable_fails_open(voice_env, no_unread):
    """master 没应答 / 会话接口抛错 → 不拦（关卡故障不拦发送）。"""
    voice_env["raise"] = True
    assert check_before_send("你好", session_id="s1") is None


def test_other_window_send_is_not_the_floor_gate_business(voice_env, no_unread, monkeypatch):
    """语音唤醒里发飞书/群/微信：目标是别的窗口，不跟对方抢话——对方话没说完
    也不拦（「这条回复过时了」说的是对着对方耳朵说的那句）。"""
    voice_env["snapshot"] = {"other_holds_floor": True}
    assert check_before_send("方案我发你飞书。", session_id="s1",
                             target_chat_id="ou_x") is None


def test_send_off_a_voice_wake_is_not_the_floor_gate_business(no_unread, monkeypatch):
    """唤醒不是来自语音（定时器/飞书事件），调用方又没给通道：没有「对方正在
    跟小满说话」这回事。给了通道就按通道判（见 test_send_verdict_before_speech
    第 5 节）。"""
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: "iid-g")
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_platform",
                        lambda: "timer")
    monkeypatch.setattr(wv, "voice_session_snapshot",
                        lambda iid: {"other_holds_floor": True})
    assert check_before_send("定时提醒。", session_id="s1") is None


def test_precheck_reports_the_same_gate(voice_env, gate_on, no_unread):
    voice_env["snapshot"] = {"other_holds_floor": True}
    assert send_block_reason() == {
        "gate": "other_speaking", "unread": 0, "enforced": True}
    voice_env["snapshot"] = {"other_holds_floor": False}
    assert send_block_reason() is None


# ---------------------------------------------------------------------------
# 取快照：进程内有会话直接问，没有就跨进程问
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, iid: str, snapshot: dict):
        self.instance_id = iid
        self._snap = snapshot

    def latest_input_snapshot(self) -> dict:
        return self._snap


class _FakeHub:
    def __init__(self, session):
        self._session = session


def _install_hub(monkeypatch, session):
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: _FakeHub(session))


def _install_remote(monkeypatch, resp):
    calls: list = []
    monkeypatch.setattr(
        wv, "voice_session_control_cross_process",
        lambda *a, **k: calls.append((a, k)) or resp,
    )
    return calls


def test_snapshot_in_process_session(monkeypatch):
    _install_hub(monkeypatch, _FakeSession("iid-g", {"other_holds_floor": True}))
    calls = _install_remote(monkeypatch, {"ok": False})
    assert wv.voice_session_snapshot("iid-g") == {"other_holds_floor": True}
    assert calls == []   # 进程内有会话就不跨进程


def test_snapshot_cross_process_when_session_lives_in_master(monkeypatch):
    """worker 拓扑（实例进程里 hub._session 必空）→ 经会话控制口问 master。"""
    _install_hub(monkeypatch, None)
    calls = _install_remote(monkeypatch, {"ok": True, "snapshot": {"other_holds_floor": True}})
    assert wv.voice_session_snapshot("iid-g") == {"other_holds_floor": True}
    assert calls == [(("iid-g", "get_latest_input", {}), {"timeout": 1.5})]


def test_snapshot_none_when_no_session_or_unreachable(monkeypatch):
    _install_hub(monkeypatch, None)
    _install_remote(monkeypatch, {"ok": False, "code": "no_session"})
    assert wv.voice_session_snapshot("iid-g") is None
    _install_remote(monkeypatch, None)
    assert wv.voice_session_snapshot("iid-g") is None


def test_other_instance_in_process_session_goes_cross_process(monkeypatch):
    """进程内的会话属于别的实例（页面选中≠语音绑定）→ 不拿它当本实例的。"""
    _install_hub(monkeypatch, _FakeSession("iid-other", {"other_holds_floor": True}))
    _install_remote(monkeypatch, {"ok": True, "snapshot": {"other_holds_floor": False}})
    assert wv.voice_session_snapshot("iid-g") == {"other_holds_floor": False}


def test_stop_playback_cross_process_when_session_lives_in_master(monkeypatch):
    """从实例进程发起的停播：本进程的 stop_playback 够不着 master 的队列，
    经会话控制口的 stop_playback 让 master 停。"""
    _install_hub(monkeypatch, None)
    calls = _install_remote(monkeypatch, {"ok": True})
    assert wv.voice_stop_playback("iid-g") is True
    assert calls == [(("iid-g", "stop_playback", {}), {})]
    _install_remote(monkeypatch, None)
    assert wv.voice_stop_playback("iid-g") is False


# ---------------------------------------------------------------------------
# 会话侧：快照里的 other_holds_floor 与播报收货门同一个判定来源
# ---------------------------------------------------------------------------


def _floor_session(monkeypatch, *, floor_active: bool, decision):
    session = wv.WebVoiceSession.__new__(wv.WebVoiceSession)
    session._gates = "floor" if floor_active else "legacy"
    session._core = object() if decision is not None else None
    session._core_broken = False
    session._last_speech_at = 0.0
    session._last_vad_speech_at = 0.0
    session._last_partial_new_at = 0.0
    seen: list = []

    def _core_event(method, *args, **kwargs):
        seen.append(method)
        return decision

    session._core_event = _core_event
    monkeypatch.setattr(
        wv.WebVoiceSession, "floor_active", property(lambda self: floor_active),
    )
    return session, seen


def test_session_other_holds_floor_reads_the_speak_decision(monkeypatch):
    session, seen = _floor_session(
        monkeypatch, floor_active=True, decision=wv.speak_gate.Decision.YIELD,
    )
    assert session.other_holds_floor() is True
    assert seen == ["speak_decision"]   # 只问这一个判定，不带让位副作用


def test_session_other_holds_floor_false_when_floor_is_free(monkeypatch):
    session, _ = _floor_session(
        monkeypatch, floor_active=True, decision=wv.speak_gate.Decision.PLAY,
    )
    assert session.other_holds_floor() is False


def test_session_other_holds_floor_none_when_floor_model_not_in_charge(monkeypatch):
    session, seen = _floor_session(monkeypatch, floor_active=False, decision=None)
    assert session.other_holds_floor() is None
    assert seen == []


def test_snapshot_carries_other_holds_floor_only_when_known(monkeypatch):
    session, _ = _floor_session(
        monkeypatch, floor_active=True, decision=wv.speak_gate.Decision.YIELD,
    )
    assert session.latest_input_snapshot()["other_holds_floor"] is True
    session, _ = _floor_session(monkeypatch, floor_active=False, decision=None)
    assert "other_holds_floor" not in session.latest_input_snapshot()


def test_snapshot_survives_the_floor_fact_breaking(monkeypatch):
    """发言权事实是快照的附加项：取它出错不能连累三态本身（模型每次都问这个工具）。"""
    session, _ = _floor_session(
        monkeypatch, floor_active=True, decision=wv.speak_gate.Decision.YIELD,
    )

    def _boom():
        raise RuntimeError("发言权模型坏了")

    monkeypatch.setattr(wv.WebVoiceSession, "other_holds_floor", _boom)
    snapshot = session.latest_input_snapshot()
    assert "other_holds_floor" not in snapshot
    assert set(snapshot) == {"seconds_since_last_speech", "asr_active", "done_threshold_s", "is_done"}


def test_the_floor_fact_is_for_the_send_gate_only(monkeypatch):
    """发言权事实挂在会话快照上（实例进程里的发送关卡只能经它跨进程取），但
    不随 get_latest_input 的回执出——模型看到的返回字段不变。"""
    import json

    from interfaces.tools.voice_tools import _latest_input_reply

    session, _ = _floor_session(
        monkeypatch, floor_active=True, decision=wv.speak_gate.Decision.YIELD,
    )
    snapshot = session.latest_input_snapshot()
    assert snapshot["other_holds_floor"] is True
    reply = json.loads(_latest_input_reply(snapshot, "主人", ""))
    assert "other_holds_floor" not in reply
    assert reply["ok"] is True and reply["attending"] == "主人"
    assert set(reply) == {"ok", "attending"} | {
        k for k in snapshot if k != "other_holds_floor"}
