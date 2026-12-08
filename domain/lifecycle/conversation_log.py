"""退役过渡 shim（批B）：账本归 messages.db、语音入口改名 voice_channel。

真身：语音入口编排 → domain.lifecycle.voice_channel；账本读写 →
domain.messages。本文件仅存为「在途未提交 import 面」（另一会话 WIP 的
agent.py is_voice_channel / sense_tools.py read_conversation 等）的平滑层，
其会话提交并清扫后整删（批C 退役清单）。新代码禁止 import 本模块。
"""

from __future__ import annotations

from domain.lifecycle.voice_channel import (  # noqa: F401 语音入口编排真身
    mark_stream_delivered,
    pop_stream_delivered,
    record_voice_inbound,
    resolve_bound_voice_channel,
    resolve_voice_channel,
    submit_voice_channel_message,
)
from domain.messages import (  # noqa: F401 账本+通道语义真身
    VOICE_LEGACY_CHANNEL,
    APP_GROUP_CHANNEL_PREFIX,
    channel_chat_type,
    channel_platform,
    group_channel_id,
    group_id_from_channel,
    is_app_group_channel,
    is_voice_channel,
    log_conversation,
    read_conversation,
    read_recent_sent_from_db,
    voice_channel_chat_id,
)

__all__ = [
    "mark_stream_delivered", "pop_stream_delivered", "record_voice_inbound",
    "resolve_bound_voice_channel", "resolve_voice_channel",
    "submit_voice_channel_message",
    "VOICE_LEGACY_CHANNEL", "APP_GROUP_CHANNEL_PREFIX", "channel_chat_type",
    "channel_platform", "group_channel_id", "group_id_from_channel",
    "is_app_group_channel", "is_voice_channel", "log_conversation",
    "read_conversation", "read_recent_sent_from_db", "voice_channel_chat_id",
]
