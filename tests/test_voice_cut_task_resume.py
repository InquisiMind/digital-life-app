"""voice_cut 超限收尾对齐 _force_wrap_up：干过活的唤醒被连续打断后留有界续跑。

病理（真机 wake#6054 实案，2026-12-28 10:59）：107 次工具调用的活干到一半，
用户连续插话 → voice_cut 连续超 3 次 → 裸 return blocked，既无结语、无进度
快照、也无续跑闹钟；用户说完就停的话 session 到此终止，进行中的任务静默
搁置，直到人再戳一下。

对照：轮数上限的 _force_wrap_up（同为非自愿 blocked 收尾）有 30 分钟自动
续跑闹钟 + progress snapshot。本测试锁：**动过工作类工具**的唤醒被连续打断
时同样留有界续跑；纯对话被掐不设（那是合法让话，不造噪音闹钟）。
不改变口播行为：final_response 仍是被掐的半截或「（被打断）」。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from domain.lifecycle import runtime_context as rc
from infrastructure.ai.agent import AIAgent


def _reply(content: str, finish: str = "stop", tool_calls=None) -> dict:
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"message": message,
            "raw": {"choices": [{"message": message, "finish_reason": finish}]}}


def _tool(name: str, tid: str = "call_1") -> dict:
    return _reply("", "tool_calls", tool_calls=[
        {"id": tid, "type": "function",
         "function": {"name": name, "arguments": "{}"}},
    ])


@pytest.fixture
def loop(tmp_path, monkeypatch):
    import interfaces.tools  # noqa: F401
    from interfaces.tools.registry import registry as tool_registry

    monkeypatch.setattr("infrastructure.config.get_app_instance_id",
                        lambda instance_id=None: "")
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.list_unconsumed_backlog",
                        lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.emit_event", lambda *a, **k: None)
    alarms: list[dict] = []

    def _fake_set_alarm(event_kind, fire_at, payload=None):
        alarms.append({"kind": event_kind, "fire_at": fire_at,
                       "payload": dict(payload or {})})
        return len(alarms)

    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm", _fake_set_alarm)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.clear_wait_intent", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair", lambda: None)
    monkeypatch.setattr("domain.tool_visibility.grant_wake", lambda *a, **k: None)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.features_lane.spawn_query_features_if_enabled",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(tool_registry, "dispatch", lambda name, arguments, session_id="": "{}")

    state: dict = {"script": [], "calls": 0, "appended": [], "alarms": alarms}

    ag = AIAgent(model="test-model", base_url="http://127.0.0.1:9/v1",
                 api_key="k", logs_dir=tmp_path / "sessions")
    ag.session_db = None
    ag.audit_ctx = None
    ag._append_message = lambda *a, **k: state["appended"].append((a, k))
    ag._write_log = lambda *a, **k: None
    ag._dump_llm_input = lambda *a, **k: None
    ag._dump_llm_payload = lambda *a, **k: None
    ag._record_token_usage = lambda *a, **k: None
    ag._note_tool_usage = lambda *a, **k: None
    ag._spawn_refiner_if_needed = lambda *a, **k: None
    ag._has_uninjected_signalled_events = lambda: False
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None

    def _fake_chat(messages):
        state["calls"] += 1
        idx = min(state["calls"] - 1, len(state["script"]) - 1)
        return state["script"][idx]

    ag._chat = _fake_chat

    def _run(script):
        state["script"] = script
        state["calls"] = 0
        state["appended"] = []
        state["alarms"].clear()
        ag._noop_warn_count = 1  # 跳过独白提醒轮，聚焦 voice_cut 路径
        token = rc.set_model_context("", ())
        try:
            return ag.run_conversation("他说了什么", conversation_history=[],
                                       task_id="s-cut")
        finally:
            rc.reset_model_context(token)

    return SimpleNamespace(run=_run, state=state)


def test_interrupted_after_task_work_schedules_bounded_resume(loop):
    """干过活（terminal）的唤醒被连续掐超限 → 留 30 分钟续跑闹钟，不被静默搁置。"""
    cut = _reply("", finish="voice_cut")
    out = loop.run([_tool("terminal"), cut, cut, cut, cut])
    assert out["status"] == "blocked"
    assert out.get("error") is None
    alarms = loop.state["alarms"]
    assert len(alarms) == 1, f"期望 1 条续跑闹钟，实际 {alarms}"
    a = alarms[0]
    assert a["kind"] == "timer"
    assert "打断" in a["payload"].get("reason", "")
    assert "打断" in a["payload"].get("mental_context", "")


def test_pure_chat_interruption_does_not_schedule_resume(loop):
    """纯对话（没动过工作工具）被连续掐 → 不设闹钟，保持让话语义，不造噪音。"""
    cut = _reply("", finish="voice_cut")
    out = loop.run([cut, cut, cut, cut])
    assert out["status"] == "blocked"
    assert out.get("error") is None
    assert loop.state["alarms"] == []


def test_interrupted_final_text_unchanged(loop):
    """收尾口径不变：final 仍是被掐的半截或「（被打断）」，不往人嘴里塞话。"""
    cut = _reply("", finish="voice_cut")
    out = loop.run([_tool("terminal"), cut, cut, cut, cut])
    assert out["final_response"] == "（被打断）"


def test_single_interruption_still_continues(loop):
    """≤3 次被掐照旧重拼续跑（既有行为不回归），不设闹钟。"""
    out = loop.run([_tool("terminal"),
                    _reply("", finish="voice_cut"),
                    _reply("好的，接着说。")])
    assert out["status"] == "completed"
    assert out["final_response"] == "好的，接着说。"
    assert loop.state["alarms"] == []
