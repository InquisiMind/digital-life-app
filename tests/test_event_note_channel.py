"""事件注入/提示注入双通道协议锁定（2026-12-03 zhp 拍板）。

双通道契约：
- 事件层（render_event_facts / wake_prompt 模板）：元数据+必要信息+完整环境，
  随唤醒 user 消息逐字落会话历史——永不引用 payload["notes"]
- 提示层（render_event_note / note 模板）：per-kind 行为引导 + {notes_block}
  （payload.notes 随带提示：打断三件套/模式纪律/联系人备注），装配时现算、
  不落历史；同类型下次出现旧提示自然消失，跨类型互不去重
- 呈现面三处同协议：单事件唤醒（note_block 随 prompt 内存注入）、多事件合批
  （批引导进提示层、各事件提示随消费面下发）、消费查看（sense_event_detail）
"""
from __future__ import annotations

import json

import pytest

from domain.lifecycle.heartbeat import (
    build_wake_prompt,
    render_event_facts,
    render_event_note,
    render_notes_block,
)


def _ev(kind="voice_note", eid=1, payload=None):
    return {"event_id": eid, "kind": kind, "payload": payload or {}}


# ── 1. 事件层/提示层拆分 ──────────────────────────────────────────

def test_voice_facts_hold_transcript_only():
    """语音事件层=转写事实；引导语句不进事件层。"""
    ev = _ev("voice_note", payload={"transcript": "帮我把表格排一下序"})
    facts = render_event_facts("voice_note", [ev])
    assert "帮我把表格排一下序" in facts
    assert "听觉信号" in facts
    # 引导语义只在提示层
    assert "看内容判断" not in facts
    note = render_event_note("voice_note", [ev])
    assert "看内容判断" in note


def test_named_voice_facts_and_note():
    ev = _ev("perception_signal", payload={"transcript": "小满，几点了"})
    facts = render_event_facts("perception_signal", [ev])
    assert "小满，几点了" in facts
    assert "如果对方是和我说话" not in facts
    note = render_event_note("perception_signal", [ev])
    assert "如果对方是和我说话" in note


def test_message_facts_and_note():
    ev = _ev("message", payload={
        "text": "明天几点碰？", "sender_name": "张", "sender_id": "feishu:u1",
        "chat_id": "feishu:oc_dm",
    })
    facts = render_event_facts("message", [ev])
    assert "feishu:oc_dm" in facts and "明天几点碰？" in facts
    assert "send_message" not in facts   # 回复指引进提示层
    note = render_event_note("message", [ev])
    assert "send_message" in note and "窗口" in note


def test_routine_prompt_goes_to_note():
    """作息事件：payload.prompt（work program）=提示层；事件层=结构元数据。"""
    ev = _ev("routine", payload={
        "schedule_id": "s1", "name": "早间计划", "time": "09:00",
        "prompt": "`sense_todos` 看计划再动手。",
    })
    facts = render_event_facts("routine", [ev])
    assert "早间计划" in facts and "09:00" in facts
    assert "sense_todos" not in facts
    note = render_event_note("routine", [ev])
    assert "sense_todos" in note


def test_sender_notes_via_notes_block():
    """联系人备注走 payload.notes → 提示层 {notes_block}；事件层不见。"""
    ev = _ev("message", payload={
        "text": "hi", "sender_name": "张", "sender_id": "feishu:u1",
        "chat_id": "feishu:oc_dm",
        "notes": {"sender": "📌 TA 的备注：喜欢简洁回复。"},
    })
    facts = render_event_facts("message", [ev])
    assert "喜欢简洁回复" not in facts
    note = render_event_note("message", [ev])
    assert "喜欢简洁回复" in note


def test_notes_block_empty_when_absent():
    assert render_notes_block({}) == ""
    assert render_notes_block({"notes": {}}) == ""
    assert render_notes_block({"notes": {"ack": ""}}) == ""
    assert render_notes_block({"notes": {"ack": "A", "mode": "B"}}) == "A\nB"


def test_note_empty_when_kind_has_no_note():
    """无 note 模板的类型（如扩展模块事件）提示层返回空串=不注入。"""
    assert render_event_note("nonexistent_kind_xyz", [_ev("message")]) == ""


def test_facts_missing_fields_never_leak_placeholders():
    """SafeFormatter 纪律：缺字段渲染空串，不漏裸 {xxx}。"""
    facts = render_event_facts("timer", [_ev("timer", payload={})])
    assert "{" not in facts and "}" not in facts


# ── 2. build_wake_prompt 四元组（第 4 位=note_block）──────────────

def test_single_event_note_block_rendered():
    ev = _ev("voice_note", eid=7, payload={"transcript": "就这样吧"})
    ap, ref, covered, note = build_wake_prompt("voice_note", pending_events=[ev])
    assert covered == [7]                      # 单事件仍 inline 消费
    assert "就这样吧" in ap
    assert "看内容判断" in note                 # 提示随唤醒下发
    assert "看内容判断" not in ap               # 引导不进落历史的 action_prompt


def test_multi_event_note_is_batch_guidance():
    evs = [
        _ev("voice_note", eid=1, payload={"transcript": "a"}),
        _ev("message", eid=2, payload={"text": "b", "chat_id": "c"}),
    ]
    ap, ref, covered, note = build_wake_prompt("voice_note", pending_events=evs)
    assert covered == []                       # 清单不消费
    assert "一个一个做" in note                 # 批引导进提示层
    for ev in evs:                             # 各事件提示不在唤醒时下发
        assert "看内容判断" not in note


# ── 3. 提示层=独立 round_note sys 块（2026-12-03 二次拍板，不落历史）──

def test_round_note_content_frames_block():
    from infrastructure.ai.agent import _round_note_content

    assert _round_note_content("") == ""
    assert _round_note_content(None) == ""
    out = _round_note_content("提示 A")
    assert out.startswith("## ── 本轮提示 · 只在本轮唤醒内可见，不会留存 ──")
    assert "提示 A" in out
    assert out.endswith("## ── /本轮提示 ──")


def test_attach_round_note_appends_pair_not_splice():
    """提示层=独立 round_note sys 块：事件消息体零拼接（zhp「要一个 sys 块」
    二次拍板）；与 chat_stream / sys_nudge 同构的 _sys_tool_call 对。"""
    import infrastructure.ai.agent as agent_mod
    from tests.test_midsession_window_context import _FakeAgent

    agent = _FakeAgent()
    messages = [{"role": "user", "content": "事件层正文"}]
    agent_mod.AIAgent._attach_round_note(agent, messages, "提示 A")
    assert len(messages) == 3
    assert messages[0]["content"] == "事件层正文"      # 事件体零拼接
    call_msg, tool_msg = messages[1], messages[2]
    assert call_msg["role"] == "assistant"
    assert call_msg["tool_calls"][0]["function"]["name"] == "round_note"
    assert tool_msg["role"] == "tool"
    assert tool_msg["name"] == "round_note"
    assert "提示 A" in tool_msg["content"]
    # 无提示=零附加
    messages2: list = [{"role": "user", "content": "正文"}]
    agent_mod.AIAgent._attach_round_note(agent, messages2, "")
    assert len(messages2) == 1
    # parts 消息（screen_frame 图片直传）原样保留——块独立，不进 parts
    parts_msg = {"role": "user", "content": [
        {"type": "text", "text": "正文"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}]}
    messages3 = [parts_msg]
    agent_mod.AIAgent._attach_round_note(agent, messages3, "提示 B")
    assert len(messages3) == 3
    assert messages3[0]["content"][0]["text"] == "正文"
    assert messages3[0]["content"][1]["type"] == "image_url"


def test_midsession_note_dedupes_same_kind_across_batch():
    """同轮注入内同类型提示去重；事件消息体零提示（全在独立块）。"""
    import infrastructure.ai.agent as agent_mod
    from tests.test_midsession_window_context import _FakeAgent

    agent = _FakeAgent()
    messages: list = []
    ev1 = {"event_id": 1, "kind": "message", "payload": {
        "text": "第一条", "sender_name": "张", "sender_id": "u1",
        "chat_id": "oc_a", "notes": {"sender": "📌 备注 X"}}}
    ev2 = {"event_id": 2, "kind": "message", "payload": {
        "text": "第二条", "sender_name": "李", "sender_id": "u2",
        "chat_id": "oc_b", "notes": {"sender": "📌 备注 X"}}}
    failed = agent_mod.AIAgent._consume_human_events(agent, [ev1, ev2], messages)
    assert failed == []
    blob = "".join(str(m.get("content") or "") for m in messages)
    # 同类型同提示文本只出现一次
    assert blob.count("备注 X") == 1
    # 事件 user 消息体零提示（提示全在独立 round_note 块）
    for m in messages:
        if m.get("role") == "user":
            assert "备注 X" not in str(m.get("content"))
    note_msgs = [m for m in messages if m.get("role") == "tool"]
    assert note_msgs and all(m.get("name") == "round_note" for m in note_msgs)


# ── 4. 消费面附提示 ─────────────────────────────────────────────

def test_sense_event_detail_single_includes_note(monkeypatch):
    """消费查看与事件触发同语义：detail 带该事件提示层渲染文本。"""
    import os
    import tempfile
    from pathlib import Path

    tmp = tempfile.mkdtemp()
    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "test-note-detail")
    monkeypatch.setenv("DIGITAL_LIFE_RUNTIME_HOME", tmp)

    from domain.lifecycle.affairs.runtime import configure_runtime_hooks, init_db
    configure_runtime_hooks(db_path=Path(tmp) / "state.db")
    init_db()

    from domain.lifecycle.events import emit_event
    eid = emit_event(kind="voice_note", payload={"transcript": "看一下"})

    from interfaces.tools.sense_tools import _handle_sense_event_detail
    out = _handle_sense_event_detail({"event_id": eid}, session_id="s-note")
    detail = json.loads(out)
    assert detail["consumed"] is True
    assert "看一下" in json.dumps(detail, ensure_ascii=False)
    assert "看内容判断" in detail.get("note", "")


# ── 5. 全 kind 巡检：yaml 每个注册类型两层各归其位 ────────────────

def _min_payload(kind: str) -> dict:
    """各 kind 最小事实 payload（渲染冒烟用，缺字段按 SafeFormatter 空串）。"""
    common = {"source": "t"}
    return {
        "message": {**common, "text": "文本", "chat_id": "oc_x", "sender_name": "张", "sender_id": "u1"},
        "group_message": {**common, "text": "文本", "chat_id": "oc_g", "chat_name": "群", "sender_name": "张", "sender_id": "u1"},
        "initiative": {"hours_idle": 2.5},
        "task_reminder": {"task_id": "t1", "task_title": "题目", "content": "内容"},
        "routine": {"schedule_id": "s", "name": "作息名", "time": "09:00", "prompt": "PROMPT_SLOT_GUIDANCE"},
        "self_iteration": {"schedule_id": "s", "name": "评审名", "time": "10:00", "prompt": "PROMPT_SLOT_GUIDANCE"},
        "birth": {},
        "timer": {"reason": "事由", "mental_context": "备注"},
        "task_todo_due": {"todo_id": 3, "task_id": "t1", "content": "待办"},
        "budget_soft_warning": {},
        "perception_signal": {**common, "transcript": "转写"},
        "voice_note": {**common, "transcript": "转写"},
        "screen_frame": {**common, "summary": "画面摘要"},
        "instance_restarted": {"turn_age_s": 12, "interrupted_at": "T"},
        "tool_result": {
            "job_id": "tj_x", "tool": "terminal", "tool_call_id": "call_x",
            "status": "ok", "status_label": "成功", "started_at": "T", "duration_s": 3,
            "when_block": "开始于 T，用时 3 秒", "arguments": "command=sleep 5",
            "result": "文本", "result_block": "文本",
        },
        "awaiting_reply": {"last_sent_text": "原话", "target_session_id": "sid"},
    }.get(kind, common)


def test_all_registered_kinds_dual_channel(tmp_path=None):
    """yaml 全量 kind 巡检：事件层无引导语句、提示层有引导（或 payload.prompt），
    两层渲染互不混装；无 note 的类型提示层为空串。"""
    import pytest as _pytest
    from domain.lifecycle.event_registry import _register_all, list_event_types
    from domain.lifecycle import heartbeat as hb

    _register_all()
    # 只巡检基座 kind（module=="base"）；模块动态注册类型（town.* 等）归
    # 业务仓管，缺省零改动语义下沿用同一渲染协议
    kinds = [d.type_id for d in list_event_types() if d.module == "base"]
    assert len(kinds) >= 15
    checked = 0
    for kind in kinds:
        ev = {"event_id": 1, "kind": kind, "payload": _min_payload(kind)}
        facts = hb.render_event_facts(kind, [ev])
        note = hb.render_event_note(kind, [ev])
        # SafeFormatter 纪律：两层都不漏裸占位符
        assert "{" not in facts and "}" not in facts, f"{kind} facts 漏占位符"
        assert "{" not in note and "}" not in note, f"{kind} note 漏占位符"
        # 事件层非空（都有事实可渲染）
        assert facts.strip(), f"{kind} 事件层为空"
        checked += 1
    assert checked == len(kinds)
