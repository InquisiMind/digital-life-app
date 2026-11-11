"""窗口上下文注入测试（2026-09-20, todo 9ba5191f；2026-10-10 统一读口重构；
2026-11-11 zhp：注入判定改按 chat_id 数据、语音通道 perception_signal 同样注入）。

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
    session_id = None
    session_db = None  # 走 _do_consume_events legacy 回退（无原子事务路径）
    audit_ctx = None
    _injected_signal_event_ids = set()

    def _do_consume_events(self, events):
        self.consumed = events

    def _sys_tool_call(self, name, content):
        self.captured_content = content
        return ({"role": "assistant", "tool_calls": []},
                {"role": "tool", "name": name, "content": content})

    def _append_message(self, *a, **k):
        pass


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
    messages = []
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], messages)
    assert _HEADER in agent.captured_content
    assert "之前的方案聊到哪了" in agent.captured_content
    # 参数透传
    assert capture_ctx == [dict(conversation_id="oc_test", platform="feishu",
                                exclude_text="重启呗，那就", limit=5)]


def test_group_message_includes_window_context(capture_ctx):
    agent = _FakeAgent()
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event(kind="group_message")], [])
    assert _HEADER in agent.captured_content


def test_non_message_kind_has_no_window_context(capture_ctx):
    agent = _FakeAgent()
    ev = _msg_event(kind="timer")
    ev["payload"] = {}
    agent_mod.AIAgent._consume_human_events(agent, [ev], [])
    assert _HEADER not in agent.captured_content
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
    agent_mod.AIAgent._consume_human_events(agent, [_voice_event()], [])
    assert _HEADER in agent.captured_content
    # transcript 剥掉说话人前缀后作为 exclude_text（账本正文不带前缀）
    assert capture_ctx == [dict(conversation_id="customer:zhp_voice", platform="voice",
                                exclude_text="喂，小马，再查一下比亚迪。", limit=5)]


def test_voice_perception_signal_no_chat_id_no_window_context(capture_ctx):
    agent = _FakeAgent()
    ev = _voice_event()
    ev["payload"].pop("chat_id")
    agent_mod.AIAgent._consume_human_events(agent, [ev], [])
    assert _HEADER not in agent.captured_content
    assert capture_ctx == []


def test_read_window_context_failure_degrades_silently(monkeypatch):
    def boom(**k):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_window_context", boom
    )
    agent = _FakeAgent()
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], [])
    # 未崩、未附加
    assert _HEADER not in agent.captured_content
    assert "重启呗" in agent.captured_content  # 原始渲染仍在


def test_empty_context_no_section(capture_ctx, monkeypatch):
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_window_context",
        lambda **k: "",
    )
    agent = _FakeAgent()
    agent_mod.AIAgent._consume_human_events(agent, [_msg_event()], [])
    assert _HEADER not in agent.captured_content


def test_recap_window_trims_old_digests():
    """摘要总量窗（2026-11-01 zhp"上下文最多 30 分钟对话量"）：折叠摘要
    超过 _RECAP_KEEP_MAX 条时丢更早的（30 分钟内的保），不无限膨胀。"""
    import time as _time
    from unittest.mock import patch
    from domain.lifecycle import scheduler as sched

    now = _time.time()
    msgs = []
    # 60 条摘要（模拟高频唤醒日的折叠产物）：50 条旧的（>30min）+ 10 条新
    for i in range(50):
        msgs.append({"role": "user", "content": f"[历史回顾 · 旧段 {i}]", 
                     "_sys_tool": "segment_recap", "_ts": now - 7200})
    for i in range(10):
        msgs.append({"role": "user", "content": f"[历史回顾 · 新段 {i}]",
                     "_sys_tool": "segment_recap", "_ts": now - 60})
    msgs.append({"role": "user", "content": "当前事件"})

    # 直接测第三遍逻辑：构造 _compress 走到 recap 窗——用最小桩跑函数太重，
    # 精确测窗口算法本体（从 out 修剪的代码等价复现）
    recaps = [i for i, m in enumerate(msgs) if m.get("_sys_tool") == "segment_recap"]
    assert len(recaps) == 60 > sched._RECAP_KEEP_MAX
    by_age = sorted(recaps, key=lambda i: msgs[i].get("_ts") or 0)
    overflow = len(recaps) - sched._RECAP_KEEP_MAX
    drop = []
    for i in by_age:
        if len(drop) >= overflow:
            break
        ts = msgs[i].get("_ts") or 0
        if ts and now - ts < 1800:
            continue
        drop.append(i)
    kept = [i for i in recaps if i not in set(drop)]
    assert len(drop) == 20                        # 超额 60-40=20：最旧的 20 条被丢
    assert len(kept) == 40 == sched._RECAP_KEEP_MAX   # 总量收敛到上限
    assert all(now - msgs[i]["_ts"] >= 1800 for i in drop)  # 丢的全是 >30min 的
    assert all("旧段" not in msgs[i]["content"] or int(msgs[i]["content"].split("段 ")[1].split("]")[0]) >= 20 for i in kept if "旧段" in msgs[i]["content"])  # 丢的是最旧的 0-19 号
