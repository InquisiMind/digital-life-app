"""插话不再让整轮唤醒重来（2026-12-23 zhp「插话的代价不该是整轮重来」）。

病理（真机 19:27:52 实案 12 秒）：他一开口 → 流式收声（finish_reason=
voice_cut）→ 内容为空 → 调度判 empty_response → 失败重驱 → 整个唤醒含全部
组装从零再来。

改法：voice_cut 走和抢占同一条路——不返回空、不算失败，循环 continue；
下一轮 _chat 的写后即显注入自然带上插话事件，只重发一次请求。
连续被掐超 3 次就这一轮让出（人一直在说，别抢跑道），但依然是正常返回，
不产生 empty_response。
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
    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.clear_wait_intent", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair", lambda: None)
    monkeypatch.setattr("domain.tool_visibility.grant_wake", lambda *a, **k: None)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.features_lane.spawn_query_features_if_enabled",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(tool_registry, "dispatch", lambda name, arguments, session_id="": "{}")

    state: dict = {"script": [], "calls": 0, "appended": []}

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

    def _run(script, *, noop_warned: bool = True):
        state["script"] = script
        state["calls"] = 0
        state["appended"] = []
        # 默认把「独白提醒」记成已用：本测试只关心 voice_cut 重拼，不想让
        # 无工具回合多插一轮提醒（那是另一条规矩，见 test_loop_ceiling_*）。
        ag._noop_warn_count = 1 if noop_warned else 0
        token = rc.set_model_context("", ())
        try:
            return ag.run_conversation("他说了什么", conversation_history=[],
                                       task_id="s-cut")
        finally:
            rc.reset_model_context(token)

    return SimpleNamespace(run=_run, state=state)


def test_voice_cut_continues_without_empty_response(loop):
    """被掐一次 → 不返回空、不判失败；只多重发一次请求，不是整轮重来。

    口径：拿「没被掐」的同一段脚本当基线——两者都含「独白提醒」那一轮
    （无工具回合会插一条提醒，与本改动无关），差出来的那一次就是被掐的
    重拼，且**没有**变成 empty_response/重驱。"""
    base = loop.run([_reply("你好，我在。")])
    base_calls = loop.state["calls"]
    out = loop.run([_reply("我先说", finish="voice_cut"),
                    _reply("你好，我在。")])
    assert out["status"] == "completed"
    assert out["final_response"] == "你好，我在。"
    assert out.get("error") is None
    assert loop.state["calls"] == base_calls + 1


def test_voice_cut_keeps_what_was_already_said(loop):
    """真说出口的半截照常入历史（前端已标「未播完」），不是凭空丢掉。"""
    loop.run([_reply("我说到一半", finish="voice_cut"),
              _reply("在的。")])
    roles = [(a[1], a[2], kw.get("finish_reason"))
             for a, kw in loop.state["appended"] if len(a) > 2]
    assert ("assistant", "我说到一半", "voice_cut") in roles


def test_endless_interruption_gives_the_floor_back(loop):
    """一直被掐（人一直在说）→ 第四次让出这一轮，但仍是正常返回不是失败。"""
    cut = _reply("", finish="voice_cut")
    out = loop.run([cut, cut, cut, cut])
    assert out["status"] == "blocked"
    assert out.get("error") is None                # 不是 empty_response
    assert loop.state["calls"] == 4                # 前 3 次重拼，第 4 次收手
