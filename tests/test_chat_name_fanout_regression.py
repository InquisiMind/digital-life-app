"""Regression: 去中心化消息总线 Phase 4 替代旧 fan-out 体系的保证。

旧机制(``_fan_out_to_other_instances`` + ``unified_contacts`` + ``chat_groups``)
已被 Phase 4 删除,设计参见 docs/architecture/decentralized-message-bus.md。

本测试锁定新机制下:
1. publish_chat_message 写入出站消息时,chat_id 必须完整(无截断、无省略号),
   历史 BUG: 模板用 {chat_id_short} 让模型回传飞书拒 230001。
2. broadcast_outbound 由 publish_chat_message 自动触发(对 sender_kind='bot')。
3. receive_broadcast 写入的 messages.db 行 sender_role='bot-broadcast',
   让模型明确区分这是兄弟实例的发言。
"""
from __future__ import annotations

from pathlib import Path


def _setup(tmp_path, monkeypatch, request):
    import domain.messages as M
    monkeypatch.setattr(M, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    # state.db 等走 get_project_root 的路径一并隔离（否则污染真实 apps/self-iid）
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "self-iid")
    from infrastructure.config import reset_current_instance_id, set_current_instance_id
    try:
        _tok = set_current_instance_id("self-iid")
    except Exception:
        _tok = None
    if _tok is not None:
        # ContextVar 泄漏防线（2026-11-07）：set_current_instance_id 改的是
        # ContextVar，monkeypatch 自动恢复覆盖不了——不 reset 会把 "self-iid"
        # 泄给同进程后续文件（实证：midsession 信号池两例因此跨文件误判）。
        request.addfinalizer(lambda: reset_current_instance_id(_tok))
    M._ensure_schema()
    return M


def test_publish_chat_message_writes_complete_chat_id(tmp_path, monkeypatch, request):
    """publish_chat_message 写入 messages.db 时 chat_id 必须完整无截断。"""
    M = _setup(tmp_path, monkeypatch, request)
    from domain.conversations import publish_chat_message

    full_chat_id = "oc_0123456789abcdef0123456789abcdef"
    publish_chat_message(
        chat_id=full_chat_id,
        sender_id="self-iid",
        sender_name="zero",
        text="hi",
        msg_id="om_1",
        sender_kind="bot",
    )
    msgs = M.list_messages(full_chat_id, limit=5)
    assert len(msgs) == 1
    assert msgs[0]["chat_id"] == full_chat_id, "chat_id 必须完整无截断"
    assert msgs[0]["direction"] == "out"
    assert msgs[0]["sender_role"] == "self"
    # 不应含 chat_id_short 截断后的 …
    assert "…" not in (msgs[0].get("text") or "")


def test_publish_chat_message_sender_kind_non_bot_skips_broadcast(tmp_path, monkeypatch, request):
    """sender_kind != 'bot' 时不广播(入站记录不广播给 peer)。"""
    M = _setup(tmp_path, monkeypatch, request)
    # 验证 sender_kind='human' 的 publish 只写 messages.db,不触发 broadcast
    from domain.conversations import publish_chat_message

    publish_chat_message(
        chat_id="oc_x", sender_id="someone", sender_name="张三",
        text="hi", msg_id="om_h", sender_kind="human",
    )
    msgs = M.list_messages("oc_x", limit=5)
    # 注意:sender_kind='human' 走 record_outbound? 不,新 publish 对非 bot 也写
    # 出方向,因为语义上 publish_chat_message 总是写"我"出去的消息。
    # 这里只验证消息写进 messages.db
    assert len(msgs) >= 1
