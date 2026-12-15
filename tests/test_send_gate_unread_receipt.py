"""关卡一拦截回执带未读原话 + 按发送目标通道拉流水（2026-12-14 施工单三）。

事实（线上判案）：浩普案回执只有「有 1 条新消息未读」+「（无可用 chat_id，
无法加载历史）」——_unread_entry 建好了条目（text/sender 齐全）却没装进
response，模型盲重发；历史只认「当前 wake 所属 chat」，例行唤醒没有事件源
chat 必空。改法（zhp 两点纠偏后定稿）：①回执自带 unread_messages 原话；
②历史按【发送调用的目标通道】拉（与关卡二同机制），未给 target 时保留
事件源回退（普通事件内回复不受影响）。
"""
from unittest.mock import patch

import pytest

from domain.lifecycle import communication


def _fake_event(eid: int, text: str, sender: str = "浩普") -> dict:
    return {
        "event_id": eid,
        "kind": "message",
        "payload": {"text": text, "sender_name": sender},
    }


@pytest.fixture
def no_gate_two():
    """关卡二放行（目标通道已查看），专注测关卡一回执。"""
    from domain.lifecycle import channel_views

    with channel_views._lock:
        channel_views._viewed_channels.clear()
    channel_views.mark_channel_viewed("oc_target", session_id="tx_a")
    yield
    with channel_views._lock:
        channel_views._viewed_channels.clear()


def test_receipt_carries_unread_text(no_gate_two) -> None:
    """拦截回执自带未读原话（谁说了什么）——不再只报条数让模型盲重发。"""
    events = [
        _fake_event(11, "家里有没有能长期开着的设备"),
        _fake_event(12, "扫地机是什么型号", sender="浩普"),
    ]
    with patch("domain.lifecycle.events.pop_due_events", return_value=events), \
         patch("domain.lifecycle.session_events.peek_signalled_events",
               return_value=[]), \
         patch("domain.lifecycle.communication._build_recent_chat_log",
               return_value=None):
        result = communication.check_before_send(
            "补一个信息", session_id="tx_a", target_chat_id="oc_target")
    assert result is not None and result["sent"] is False
    assert result["unread_messages"] == [
        {"sender": "浩普", "text": "家里有没有能长期开着的设备"},
        {"sender": "浩普", "text": "扫地机是什么型号"},
    ]
    assert "unread_messages" in result["result_summary"]


def test_receipt_history_by_target_channel(no_gate_two) -> None:
    """历史按发送调用的目标通道拉（与关卡二同机制），不再认 wake 源 chat。"""
    with patch("domain.lifecycle.events.pop_due_events", return_value=[
        _fake_event(11, "在么"),
    ]), \
         patch("domain.lifecycle.session_events.peek_signalled_events",
               return_value=[]), \
         patch("domain.lifecycle.communication._build_recent_chat_log",
               return_value="alice：你上次说的方案发我下") as m_log:
        result = communication.check_before_send(
            "收到", session_id="tx_a", target_chat_id="oc_target")
    m_log.assert_called_once_with("oc_target")     # 显式用发送目标通道
    assert result["recent_chat_log"] == "alice：你上次说的方案发我下"


def test_receipt_history_empty_target_keeps_wake_fallback(no_gate_two) -> None:
    """未给 target（普通事件内回复）→ 保留事件源回退，历史照常带。"""
    with patch("domain.lifecycle.events.pop_due_events", return_value=[
        _fake_event(11, "在么"),
    ]), \
         patch("domain.lifecycle.session_events.peek_signalled_events",
               return_value=[]), \
         patch("domain.lifecycle.communication._build_recent_chat_log",
               return_value=None) as m_log:
        communication.check_before_send("收到", session_id="tx_a")
    m_log.assert_called_once_with("")              # 空目标 → _build 内部回退事件源
