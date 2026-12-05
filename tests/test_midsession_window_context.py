"""注入上下文测试（2026-09-20 建；2026-10-10 统一读口；2026-12-02 收口改制）。

2026-12-02 zhp 收口改制，本文件锁定三件事：
  1. 事件体内 {recent_context}「本窗口最近对话」窗口块**退役**——流水载体
     唯一化归 chat_stream sys 块（scheduler._inject_chat_stream_block），
     事件体不再重带窗口流水（zhp「作为 sys 块注入而非写入事件内部」+
     18:55 真机「这不还在嘛」实锤：novel-only 缩到 2 行仍回声刚答完的一轮）
  2. 语音模式提示进提示层（payload.notes）——2026-12-03 双通道拍板后
     事件层不再含任何提示文本，「会话域一次性」账本语义随之消亡
     （提示不落历史=天然无重复），锁定「事件层零提示」不变量
  3. 会话域账本语义（chat_stream 沿用）：同 session 去重、换 session
     重置、增量补新行
"""
from __future__ import annotations

import pytest

import infrastructure.ai.agent as agent_mod

_HEADER = "本窗口最近对话"


@pytest.fixture(autouse=True)
def _clear_window_memo():
    """会话域账本是 heartbeat 模块级状态，跨用例必须清。"""
    from domain.lifecycle import heartbeat as hb

    hb._WINDOW_INJECTED.clear()
    yield
    hb._WINDOW_INJECTED.clear()


class _FakeAgent:
    instance_id = "test-window-ctx"
    model = ""
    session_id = None
    session_db = None
    audit_ctx = None
    _sys_tool_counter = 0
    _injected_signal_event_ids = set()

    def _do_consume_events(self, events):
        self.consumed = events

    def _append_message(self, *a, **k):
        pass

    def _sys_tool_call(self, name, content):
        """与 agent._sys_tool_call 同构的 fake 对（round_note 块用）。"""
        _FakeAgent._sys_tool_counter += 1
        tid = f"sys_{_FakeAgent._sys_tool_counter:03d}"
        return (
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": tid, "type": "function",
                             "function": {"name": name, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": tid, "name": name, "content": content},
        )

    # 借用真实现：_attach_round_note 只依赖 _sys_tool_call / audit_ctx，
    # fake 走真逻辑才能锁住「独立块、零拼接」的真实形态
    _attach_round_note = agent_mod.AIAgent._attach_round_note


def _injected_text(messages: list) -> str:
    """注入形态：事件渲染文本在单条 user 注入消息里；提示层是独立
    round_note sys 块（2026-12-03 二次拍板），不在事件消息体里。"""
    users = [m for m in messages if m.get("role") == "user"]
    assert users, "注入后应有事件 user 消息"
    content = users[-1]["content"]
    return content if isinstance(content, str) else str(content)


def _msg_event(kind="message", text="重启呗，那就", chat_id="oc_test"):
    return {"event_id": 1, "kind": kind, "display_name": "人类消息",
            "description": "", "payload": {"text": text, "chat_id": chat_id, "platform": "feishu"}}


def _voice_event(chat_id="customer:zhp_voice"):
    return {"event_id": 2, "kind": "perception_signal", "display_name": "语音消息",
            "description": "",
            "payload": {"source": "voice_session", "media": "voice",
                        "transcript": "未知说话人：喂，小马，再查一下比亚迪。",
                        "chat_id": chat_id, "platform": "voice",
                        "speaker_label": "未知说话人", "sender_name": "未知说话人",
                        "reply_channel": "voice"}}


# ── 1. 窗口块退役 ──────────────────────────────────────────────

def test_window_block_retired_message():
    """message 唤醒不再带「本窗口最近对话」块（流水归 chat_stream sys 块）。"""
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    text = _injected_text(messages)
    assert _HEADER not in text
    assert "重启呗，那就" in text  # 事件本体渲染仍在


def test_window_block_retired_group_message():
    agent = _FakeAgent()
    messages: list = []
    ev = _msg_event(kind="group_message")
    agent_mod.AIAgent._consume_human_events(agent, [ev], messages)
    assert _HEADER not in _injected_text(messages)


def test_window_block_retired_voice():
    """语音 perception_signal 同样不再带窗口块（提示语正文照旧）。"""
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_voice_event()], messages)
    text = _injected_text(messages)
    assert _HEADER not in text
    assert "喂，小马，再查一下比亚迪" in text


# ── 2. 提示层收编（2026-12-03 双通道：事件层零提示）──────────────

def test_voice_mode_note_in_note_layer_only():
    """mode note 走 payload.notes 提示层：事件层（落历史）永不含提示文本；
    提示层渲染带出且逐轮可重复（不落历史=无需去重，账本语义消亡）。"""
    ev = _voice_event()
    ev["payload"]["notes"] = {"mode": "现在是环境收音模式。"}
    from domain.lifecycle import heartbeat as hb

    facts = hb.render_event_facts("perception_signal", [ev], session_id="s9")
    assert "听觉信号" in facts          # 事件层事实仍在
    assert "环境收音" not in facts      # 事件层零提示
    note = hb.render_event_note("perception_signal", [ev], session_id="s9")
    assert "环境收音" in note           # 提示层带出
    note_again = hb.render_event_note("perception_signal", [dict(ev)], session_id="s9")
    assert note_again == note           # 逐轮同渲染（历史不留=天然无重复）


def test_round_note_is_separate_block():
    """mid-session 注入同协议：事件消息体零拼接，提示走独立 round_note
    sys 块（_sys_tool_call 对，zhp「要一个 sys 块」二次拍板）。"""
    agent = _FakeAgent()
    messages: list = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    assert messages[0]["role"] == "user"
    assert "重启呗，那就" in messages[0]["content"]
    assert "send_message" not in messages[0]["content"]   # 事件体零提示
    note_msgs = [m for m in messages[1:] if m.get("role") == "tool"]
    assert note_msgs and note_msgs[0].get("name") == "round_note"
    assert "send_message" in note_msgs[0]["content"]      # 提示整块独立


# ── 3. 会话域账本语义 ──────────────────────────────────────────

def test_window_memo_session_domain_reset():
    """会话域账本：同 session 去重（全见过 → 空）；换 session 重置=整块
    重新引导；同 session 增量补新行。chat_stream 与 mode note 共用。"""
    from domain.lifecycle.heartbeat import _window_memo_seen

    lines = ["[10:02] 李明：方案聊到哪了", "[10:03] 我：第二节"]
    assert _window_memo_seen("k", list(lines), session_id="s1") == lines
    assert _window_memo_seen("k", list(lines), session_id="s1") == []
    assert _window_memo_seen("k", list(lines), session_id="s2") == lines
    assert _window_memo_seen("k", ["[10:04] 新行"], session_id="s2") == ["[10:04] 新行"]
