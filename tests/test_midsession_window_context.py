"""窗口上下文注入测试（2026-09-20, todo 9ba5191f；2026-10-10 统一读口重构；
2026-11-11 zhp：注入判定改按 chat_id 数据、语音通道 perception_signal 同样注入；
2026-11-14 注入形态收敛：渲染文本以单条 user 消息进 messages（原 sys_tool 对））。

窗口上下文（{recent_context}）由 heartbeat._resolve_event_prompt 统一填充——
wake 与 mid-session 注入共用 conversation_log 这一份窗口账本，模板裸占位、
头部由 _window_context_block 负责，空则整段不出现。本测试锁定：
  1. message/group_message → 附带上下文段（含头部）
  2. 带 chat_id 的 perception_signal（语音）→ 同样附带；无 chat_id → 不附带
  3. read_window_context 异常 → 静默降级，注入不炸
  4. exclude_text/platform 参数正确传递（语音 transcript 剥说话人前缀对齐账本）
  5. 空上下文 → 头部也不出现（不再有空标题）
"""
from __future__ import annotations

import pytest

import infrastructure.ai.agent as agent_mod

_HEADER = "本窗口最近对话"


class _FakeAgent:
    instance_id = "test-window-ctx"
    model = ""  # 无视觉判定短路用（payload 无 attachments 时不触）
    session_id = None
    session_db = None  # 走 _do_consume_events legacy 回退（无原子事务路径）
    audit_ctx = None
    _injected_signal_event_ids = set()

    def _do_consume_events(self, events):
        self.consumed = events

    def _append_message(self, *a, **k):
        pass


def _injected_text(messages: list) -> str:
    """新形态：渲染文本在单条 user 注入消息里（末条）。"""
    assert messages, "注入后 messages 不应为空"
    last = messages[-1]
    assert last["role"] == "user"
    content = last["content"]
    return content if isinstance(content, str) else str(content)


@pytest.fixture()
def capture_ctx(monkeypatch):
    calls = []

    def fake_read(conversation_id, platform="", exclude_text="", limit=5, self_name="我"):
        calls.append(dict(conversation_id=conversation_id, platform=platform,
                          exclude_text=exclude_text, limit=limit))
        return "[09-20 10:02] 李明：之前的方案聊到哪了"

    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_window_context", fake_read
    )
    return calls


def _msg_event(kind="message", text="重启呗，那就", chat_id="oc_test"):
    return {"event_id": 1, "kind": kind, "display_name": "人类消息",
            "description": "", "payload": {"text": text, "chat_id": chat_id, "platform": "feishu"}}


def test_message_event_includes_window_context(capture_ctx):
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    text = _injected_text(messages)
    assert _HEADER in text
    assert "之前的方案聊到哪了" in text
    # 参数透传
    assert capture_ctx == [dict(conversation_id="oc_test", platform="feishu",
                                exclude_text="重启呗，那就", limit=5)]


def test_group_message_includes_window_context(capture_ctx):
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event(kind="group_message")], messages)
    assert _HEADER in _injected_text(messages)


def test_non_message_kind_has_no_window_context(capture_ctx):
    agent = _FakeAgent()
    ev = _msg_event(kind="timer")
    ev["payload"] = {}
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [ev], messages)
    text = _injected_text(messages)
    assert _HEADER not in text
    assert capture_ctx == []


def _voice_event(chat_id="customer:zhp_voice"):
    """语音通道 perception_signal 事件（通道统一入口的 payload 形态：
    transcript 带说话人前缀、账本正文不带，无 text 字段）。"""
    return {"event_id": 2, "kind": "perception_signal", "display_name": "语音消息",
            "description": "",
            "payload": {"source": "voice_session", "media": "voice",
                        "transcript": "未知说话人：喂，小马，再查一下比亚迪。",
                        "chat_id": chat_id, "platform": "voice",
                        "speaker_label": "未知说话人", "sender_name": "未知说话人",
                        "reply_channel": "voice"}}


def test_voice_perception_signal_includes_window_context(capture_ctx):
    """2026-11-11 zhp：语音通道唤醒也要 sys 注入本通道近期聊天——
    perception_signal 带 chat_id 即注入，与 message 同一读口。"""
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_voice_event()], messages)
    text = _injected_text(messages)
    assert _HEADER in text
    # transcript 剥掉说话人前缀后作为 exclude_text（账本正文不带前缀）
    assert capture_ctx == [dict(conversation_id="customer:zhp_voice", platform="voice",
                                exclude_text="喂，小马，再查一下比亚迪。", limit=5)]


def test_voice_perception_signal_no_chat_id_no_window_context(capture_ctx):
    agent = _FakeAgent()
    ev = _voice_event()
    ev["payload"].pop("chat_id")
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [ev], messages)
    text = _injected_text(messages)
    assert _HEADER not in text
    assert capture_ctx == []


def test_read_window_context_failure_degrades_silently(monkeypatch):
    def boom(**k):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_window_context", boom
    )
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    text = _injected_text(messages)
    # 未崩、未附加
    assert _HEADER not in text
    assert "重启呗" in text  # 原始渲染仍在


def test_empty_context_no_section(capture_ctx, monkeypatch):
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_window_context",
        lambda **k: "",
    )
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    assert _HEADER not in _injected_text(messages)


def test_recap_window_trims_old_digests():
    """摘要总量窗（2026-11-01 zhp"上下文最多 30 分钟对话量"）：折叠摘要
    超过 _RECAP_KEEP_MAX 条时丢更早的（30 分钟内的保），不无限膨胀。"""
    import time as _time
    from unittest.mock import patch
    from domain.lifecycle import scheduler as sched

    now = _time.time()
    msgs = []

# ─────────────── 2026-11-30 加宽：5×100 → 10×200 ───────────────


def test_window_context_default_limit_widened_to_10(monkeypatch):
    """默认窗口 10 条（原 5 条）：连发指令串不能掉出窗口（11-30 事故）。"""
    import domain.lifecycle.conversation_log as cl

    seen = {}

    def fake_read_conversation(*, platform, conversation_id, limit, offset=0):
        seen["limit"] = limit
        return [
            {"direction": "in", "text": f"第{i}句", "sender_name": "小明",
             "created_at": f"2026-11-30T22:{i:02d}:00"}
            for i in range(20)
        ]

    monkeypatch.setattr(cl, "read_conversation", fake_read_conversation)
    out = cl.read_window_context(conversation_id="c", platform="voice")
    assert seen["limit"] == 12, "底层拉取 limit+2（10+2 防当前话占位）"
    lines = [ln for ln in out.splitlines() if ln.startswith("[")]
    assert len(lines) == 10, f"窗口应回 10 条，实际 {len(lines)}"


def test_window_context_line_truncation_200_not_100(monkeypatch):
    """单条截断 200 字（原 100）：「这个窗口你在这个窗口跟…」式指令不能被拦腰斩断。"""
    import domain.lifecycle.conversation_log as cl

    long_text = ("把这个对比文档投到左边那个「计划」窗口里去，投完给我留个记录，别发飞书链接；"
                 "补充背景：这是记忆分级压缩方案的 M0 对比稿，工程那边等着拿去改打断策略，" + "细节" * 80)

    def fake_read_conversation(*, platform, conversation_id, limit, offset=0):
        return [
            {"direction": "in", "text": long_text, "sender_name": "小明",
             "created_at": "2026-11-30T22:04:00"},
        ]

    monkeypatch.setattr(cl, "read_conversation", fake_read_conversation)
    out = cl.read_window_context(conversation_id="c", platform="voice")
    line = [ln for ln in out.splitlines() if ln.startswith("[")][0]
    kept = line.split("：", 1)[1]
    assert len(kept) == 200, f"截断应为 200 字，实际 {len(kept)}"
    # 100 字截断点之后的原文必须保留（旧实现在这里就断了）
    assert "投完给我留个记录" in kept
