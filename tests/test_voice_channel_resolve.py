"""resolve_voice_channel 真扫描路径回归锁（2026-12-08 语音落错通道事故）。

事故：批B 模块归位后 voice_channel.py 顶部漏 import read_conversation，
扫描段 NameError 被 except Exception 静默吞掉 → 每次解析都回落
VOICE_LEGACY_CHANNEL → 全部 ASR 语音行落 legacy 假通道，壳对话窗投影只认
customer:* → 语音输入不上屏（16:04~17:02 活库 50 行实锤）。

本文件专锁「库内扫描」这一段：真库真读（不 patch read_conversation），
把缺失 import 这类静默雷钉死在测试层。

2026-12-12 第二案（同一个症状：转写不上屏）：resolve 只排除内部群，飞书
私聊的会话 ID 畅通无阻——飞书消息叫醒的一次回复用嘴说了，三条语音行记到
飞书私聊名下；App 重启后会话按「库内最近一条语音行」重挂，挂到了飞书私聊
上，此后每句话都记过去，每次引擎重启重来一遍。规则（zhp）：语音通道只和
语音通道有关，会话只可能在固定的语音窗之间，不可能切到飞书去。
"""
from __future__ import annotations

import json
import logging

import pytest


@pytest.fixture()
def one_instance(tmp_path, monkeypatch):
    """tmp project root + 单实例注册表（与 test_rich_message_record 同款）。"""
    import infrastructure.config as ic

    root = tmp_path
    d = root / "apps" / "i-a" / "data"
    d.mkdir(parents=True)
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-12-08T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


def _seed_voice_rows(rows: list[tuple[str, str, str]]) -> None:
    """按 (ts, chat_id, direction) 顺序播种 voice 平台行（真写口）。"""
    import infrastructure.config as ic
    import domain.messages as dm

    token = ic.set_current_instance_id("i-a")
    try:
        for i, (ts, chat, direction) in enumerate(rows):
            dm.record_message(
                direction=direction, source="customer", chat_id=chat,
                sender_name="甲", sender_role="human" if direction == "in" else "self",
                text=f"行@{ts}", msg_ref=f"seed-{i}", platform="voice",
                chat_type="dm", ts=ts,
            )
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_follows_recent_true_channel(one_instance):
    """库内有真通道行 → 解析必须返回它（回归主案：曾经 NameError 静默吞掉
    整个扫描、永远回落 legacy）。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T16:00:00.000+08:00", "customer:x_voice", "in"),
    ])
    from domain.lifecycle.voice_channel import resolve_voice_channel

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == "customer:x_voice"
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_skips_legacy_and_group_rows(one_instance):
    """扫描窗口里 legacy 假通道与群通道都不是答案——必须继续找到真通道
    （事故现场形状：legacy 行占满窗口顶部，customer 行排在后面）。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T15:00:00.000+08:00", "customer:x_voice", "out"),
        ("2026-12-08T16:00:00.000+08:00", "voice_local_speaker", "in"),
        ("2026-12-08T16:30:00.000+08:00", "voice_local_speaker", "out"),
        ("2026-12-08T17:00:00.000+08:00", "app:group:g1", "in"),
    ])
    from domain.lifecycle.voice_channel import resolve_voice_channel

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == "customer:x_voice", (
            "legacy/group 行占窗口也不许挡住真通道")
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_falls_back_to_legacy_only_when_no_true_channel(one_instance):
    """库内只有 legacy 假通道（首装路径）→ 才允许回落 legacy。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T15:00:00.000+08:00", "voice_local_speaker", "in"),
    ])
    from domain.lifecycle.voice_channel import (
        VOICE_LEGACY_CHANNEL,
        resolve_voice_channel,
    )

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == VOICE_LEGACY_CHANNEL
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_empty_ledger_returns_legacy(one_instance):
    """空账（全新装机首次语音前）→ legacy 兜底（首装唯一路径）。"""
    import infrastructure.config as ic
    from domain.lifecycle.voice_channel import (
        VOICE_LEGACY_CHANNEL,
        resolve_voice_channel,
    )

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == VOICE_LEGACY_CHANNEL
    finally:
        ic.reset_current_instance_id(token)


# ---------------------------------------------------------------------------
# 2026-12-12：语音会话只能在语音窗之间，不可能挂到飞书去
# ---------------------------------------------------------------------------

EXTERNAL = "oc_0123456789abcdef0123456789abcdef"   # 飞书会话 ID 的形状（私聊/群都是 oc_）


def _in_wake_from(cid: str, fn):
    """在「这次唤醒发生在 cid 这个窗口」的上下文里跑 fn。"""
    from domain.lifecycle.runtime_context import (
        reset_current_event_chat_id,
        set_current_event_chat_id,
    )

    token = set_current_event_chat_id(cid)
    try:
        return fn()
    finally:
        reset_current_event_chat_id(token)


def _rows(platform: str) -> list[tuple[str, str]]:
    """实例 i-a 账本里该平台最近的行：(通道, 方向)，新→旧。"""
    import domain.messages as dm
    import infrastructure.config as ic

    token = ic.set_current_instance_id("i-a")
    try:
        return [(str(r.get("conversation_id") or ""), str(r.get("direction") or ""))
                for r in dm.read_conversation(platform=platform, limit=50, offset=0)]
    finally:
        ic.reset_current_instance_id(token)


def test_spoken_reply_is_not_filed_under_the_waking_chat(one_instance):
    """飞书消息叫醒的一次回复用嘴说了（10:42 那三条）：出站落账的通道不能
    跟着叫醒它的飞书私聊走。"""
    _seed_voice_rows([
        ("2026-12-12T10:35:00.000+08:00", "customer:x_voice", "out"),
    ])
    from domain.lifecycle.voice_channel import resolve_voice_channel
    import infrastructure.config as ic

    token = ic.set_current_instance_id("i-a")
    try:
        got = _in_wake_from(EXTERNAL, resolve_voice_channel)
    finally:
        ic.reset_current_instance_id(token)
    assert got == "customer:x_voice"


def test_session_rebinding_skips_rows_filed_outside_the_voice_window(one_instance):
    """账本最近的语音行记在外部会话名下（会话重启时的现场）→ 解析挂载目标
    必须跳过它们，挂回语音窗。"""
    _seed_voice_rows([
        ("2026-12-12T10:35:00.000+08:00", "customer:x_voice", "out"),
        ("2026-12-12T10:42:51.000+08:00", EXTERNAL, "out"),
        ("2026-12-12T10:42:55.000+08:00", EXTERNAL, "out"),
    ])
    from domain.lifecycle.voice_channel import resolve_bound_voice_channel

    assert resolve_bound_voice_channel("i-a") == "customer:x_voice"


def test_rebinding_falls_back_to_legacy_when_only_external_rows_exist(one_instance):
    """账本里只有外部会话名下的行（没有任何语音窗行）→ 也不许把外部会话
    当语音通道，宁可回落 legacy（首装语义）。"""
    _seed_voice_rows([
        ("2026-12-12T10:42:51.000+08:00", EXTERNAL, "out"),
    ])
    from domain.lifecycle.voice_channel import (
        VOICE_LEGACY_CHANNEL,
        resolve_bound_voice_channel,
    )

    assert resolve_bound_voice_channel("i-a") == VOICE_LEGACY_CHANNEL


def test_voice_window_from_context_wins_without_touching_the_ledger(one_instance):
    """上下文本身就是语音窗（语音唤醒）：直接用它，不必查库。"""
    from domain.lifecycle.voice_channel import resolve_voice_channel
    import infrastructure.config as ic

    token = ic.set_current_instance_id("i-a")
    try:
        assert _in_wake_from("customer:x_voice", resolve_voice_channel) == "customer:x_voice"
        # 客户来电挂的既有窗口（没有 _voice 后缀）也属于语音窗家族
        assert _in_wake_from("customer:c1", resolve_voice_channel) == "customer:c1"
    finally:
        ic.reset_current_instance_id(token)


def test_inbound_door_refuses_an_external_chat_id(one_instance, monkeypatch, caplog):
    """入口不收外部 IM 的会话 ID：落账与事件 payload 都回落到约定语音窗，
    并告警。"""
    import domain.lifecycle.events as ev
    from domain.lifecycle import voice_channel as cl

    captured: list[dict] = []
    monkeypatch.setattr(ev, "emit_event", lambda kind, payload: captured.append(payload) or 1)
    with caplog.at_level(logging.WARNING, logger="domain.lifecycle.voice_channel"):
        res = cl.submit_voice_channel_message(
            instance_id="i-a", text="一句话", media="text", channel_id=EXTERNAL,
            sender_id="x", sender_name="甲",
        )
    assert res["inserted"] is True
    assert _rows("voice") == [("customer:x_voice", "in")]
    assert captured[0]["chat_id"] == "customer:x_voice"
    warnings = [r.getMessage() for r in caplog.records
                if "not a local window channel" in r.getMessage()]
    assert len(warnings) == 1            # 落账与事件共用一个算法：只告警一次


def test_inbound_door_admits_app_groups_for_typed_text(one_instance, caplog):
    """内部群里打字也从这个入口落账——门卫不能把它拦到语音窗去。"""
    from domain.lifecycle.voice_channel import record_voice_inbound

    with caplog.at_level(logging.WARNING, logger="domain.lifecycle.voice_channel"):
        record_voice_inbound(instance_id="i-a", text="群里的一句话",
                             channel_id="app:group:g1", sender_id="x")
    assert _rows("app") == [("app:group:g1", "in")]
    assert _rows("voice") == []
    assert caplog.records == []


@pytest.mark.parametrize("channel,voice_window,local_window", [
    ("customer:zhp_voice", True, True),       # 主人的语音窗
    ("  customer:c1  ", True, True),          # 客户来电挂的既有窗口（认首尾空白）
    ("app:group:g1", False, True),            # 内部群：本机窗口，但不是语音窗
    (EXTERNAL, False, False),                 # 飞书私聊/群
    ("ou_0123456789abcdef", False, False),    # 飞书用户的 open_id
    ("voice_local_speaker", False, False),    # 迁移期前的假通道
    ("", False, False),
    (None, False, False),
])
def test_channel_family_predicates(channel, voice_window, local_window):
    from domain.messages import is_local_window_channel, is_voice_window_channel

    assert is_voice_window_channel(channel) is voice_window
    assert is_local_window_channel(channel) is local_window


def test_binding_leaves_a_family_trace(one_instance, monkeypatch, caplog):
    """会话挂载留一行痕——只出家族名，不带通道 ID。挂在语音窗家族=info；
    挂到别的家族=告警（解析还在漏）。事故里日志上找不到「会话挂在哪」这一行。"""
    from domain.lifecycle import voice_channel as cl

    _seed_voice_rows([
        ("2026-12-12T10:42:51.000+08:00", "customer:x_voice", "in"),
    ])
    with caplog.at_level(logging.INFO, logger="domain.lifecycle.voice_channel"):
        assert cl.resolve_bound_voice_channel("i-a") == "customer:x_voice"
    trace = [r for r in caplog.records if "voice channel bound" in r.getMessage()]
    assert len(trace) == 1 and trace[0].levelno == logging.INFO
    assert trace[0].getMessage() == "voice channel bound: instance=i-a family=voice-window"

    caplog.clear()
    monkeypatch.setattr(cl, "resolve_voice_channel", lambda: "app:group:g1")
    with caplog.at_level(logging.INFO, logger="domain.lifecycle.voice_channel"):
        assert cl.resolve_bound_voice_channel("i-a") == "app:group:g1"
    trace = [r for r in caplog.records if "voice channel bound" in r.getMessage()]
    assert len(trace) == 1 and trace[0].levelno == logging.WARNING
    assert trace[0].getMessage() == "voice channel bound: instance=i-a family=app-group"

    caplog.clear()
    monkeypatch.setattr(cl, "resolve_voice_channel", lambda: EXTERNAL)
    with caplog.at_level(logging.INFO, logger="domain.lifecycle.voice_channel"):
        cl.resolve_bound_voice_channel("i-a")
    trace = [r for r in caplog.records if "voice channel bound" in r.getMessage()]
    assert len(trace) == 1 and trace[0].levelno == logging.WARNING
    assert EXTERNAL not in trace[0].getMessage()      # 外部会话 ID 不进日志
    assert trace[0].getMessage().endswith("family=outside")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
