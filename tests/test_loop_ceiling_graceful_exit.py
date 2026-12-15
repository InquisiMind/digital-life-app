"""轮次天花板优雅收口（2026-12-14 施工：zhp 拍板「提醒出来也行」）。

事实（12-14 晚 18:52 判案）：一个 9.4 分钟的 wake 跑满绝对轮次天花板
max_iters(200)+20+10=230 轮被裸砍——模型 write_file 干到一半、无结语、无
续跑闹钟（日志还假装「执行结束」），任务停在半截直到人戳一下。根因=两套
记账并存：事件预算会随事件消费重置（软提示→硬截断的优雅出口被推远），而
range() 天花板从不重置、fallthrough 无优雅出口。

改法：①天花板双段提醒（剩 20 轮/剩 5 轮，_sys_tool_call 同构注入，模型
自己 rest 收尾）；②天花板 fallthrough 与硬截断统一走 _force_wrap_up
（强制结语+30 分钟续跑闹钟+事务推回 BLOCKED）。AGENT_LOOP_REMINDER=off
可关提醒（回退=现状）。
"""
import json
import logging
from types import SimpleNamespace

import pytest

from domain.lifecycle import runtime_context as rc
from infrastructure.ai.agent import AIAgent


def _tool_call_reply(name: str = "terminal", tid: str = "c1") -> dict:
    return {"raw": {}, "message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": tid, "type": "function",
         "function": {"name": name, "arguments": "{}"}},
    ]}}


@pytest.fixture
def loop(tmp_path, monkeypatch):
    """真实 AIAgent.run_conversation；LLM/工具/落库/事件全换桩。

    .run(history, consume_every=0) 驱动；consume_every=N → 每 N 次调用一次
    事件消费重置（模拟长活中途来新消息，12-14 实案的预算续命路径）。
    .payloads=每次 LLM 调用看到的完整 messages；.alarms=set_alarm 收账；
    .emitted=emit_event 收账。
    """
    import interfaces.tools  # noqa: F401  — 包 __init__ 把 registry 子模块影子成实例
    from interfaces.tools.registry import registry as tool_registry

    monkeypatch.setattr("infrastructure.config.get_app_instance_id",
                        lambda instance_id=None: "")
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.list_unconsumed_backlog",
                        lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.emit_event",
                        lambda kind, payload=None, **k: kind)
    alarms: list[tuple] = []
    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm",
                        lambda kind, fire_at, payload=None: alarms.append((kind, fire_at, payload)))
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair",
                        lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.clear_wait_intent",
                        lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair",
                        lambda: None)
    monkeypatch.setattr("domain.tool_visibility.grant_wake", lambda *a, **k: None)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.features_lane.spawn_query_features_if_enabled",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(tool_registry, "dispatch",
                        lambda name, arguments, session_id="": '{"ok": true}')

    state: dict = {"payloads": [], "alarms": alarms, "emitted": [], "calls": 0}

    ag = AIAgent(
        model="test-model",
        base_url="http://127.0.0.1:9/v1",
        api_key="k",
        logs_dir=tmp_path / "sessions",
    )
    ag.session_db = None
    ag.audit_ctx = None
    ag.max_iterations = 4                      # range = 4+20+10 = 34 轮
    ag._append_message = lambda *a, **k: None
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

    cfg: dict = {"consume_every": 0}

    def _fake_chat(messages):
        state["calls"] += 1
        state["payloads"].append(list(messages))
        resp = _tool_call_reply(tid=f"c{state['calls']}")
        if cfg["consume_every"] and state["calls"] % cfg["consume_every"] == 0:
            resp = {**resp, "_consumed_normal": True}   # 事件消费 → 预算重置
        return resp

    ag._chat = _fake_chat

    def _run(history=None, *, consume_every: int = 0):
        cfg["consume_every"] = consume_every
        token = rc.set_model_context("", ())
        try:
            return ag.run_conversation(
                "干个长活", conversation_history=history or [], task_id="s-ceiling")
        finally:
            rc.reset_model_context(token)

    yield SimpleNamespace(run=_run, payloads=state["payloads"],
                          alarms=alarms, emitted=state["emitted"])


def _reminder_texts(payloads) -> list[str]:
    out = []
    for p in payloads:
        for m in p:
            c = str(m.get("content") or "")
            if "系统提醒" in c:
                out.append(c)
    return out


def test_ceiling_with_budget_reset_wraps_up_gracefully(loop, caplog):
    """预算随事件消费不断重置（12-14 实案路径）→ 天花板先到 → 优雅收口。"""
    with caplog.at_level(logging.INFO, logger="infrastructure.ai.agent"):
        out = loop.run(consume_every=1)        # 每轮都消费事件=预算永不耗尽
    assert out["status"] == "blocked"
    assert "上限" in out["final_response"]
    assert "自动醒来" in out["final_response"]
    assert any("Loop ceiling reached" in r.message for r in caplog.records)
    # 续跑闹钟挂上（带进度备注）
    assert loop.alarms and loop.alarms[0][0] == "timer"
    assert loop.alarms[0][2]["reason"] == "轮数上限自动休息"
    assert "进度" in loop.alarms[0][2]["mental_context"]
    # 双段提醒都出现过：先「约 20 轮后」，后「只剩最后几轮」
    texts = _reminder_texts(loop.payloads)
    assert any("约 20 轮后" in t for t in texts)
    assert any("只剩最后几轮" in t for t in texts)
    assert texts.index(next(t for t in texts if "约 20 轮后" in t)) \
        < texts.index(next(t for t in texts if "只剩最后几轮" in t))


def test_soft_budget_hard_cutoff_unchanged(loop, caplog):
    """无事件消费：预算先到（软提示→硬截断），行为与改前一致。"""
    with caplog.at_level(logging.INFO, logger="infrastructure.ai.agent"):
        out = loop.run(consume_every=0)
    assert out["status"] == "blocked"
    assert "系统自动截断" in out["final_response"]
    assert any("Hard cutoff" in r.message for r in caplog.records)
    assert loop.alarms and loop.alarms[0][2]["reason"] == "轮数上限自动休息"
    # 软提示事件发出过（budget_soft_warning），天花板未触顶
    assert not any("Loop ceiling reached" in r.message for r in caplog.records)
    # 只该有第一段提醒（剩 20 轮在硬截断之前；剩 5 轮不到）
    texts = _reminder_texts(loop.payloads)
    assert any("约 20 轮后" in t for t in texts)
    assert not any("只剩最后几轮" in t for t in texts)


def test_reminder_env_off_still_wraps_up(loop, monkeypatch):
    """AGENT_LOOP_REMINDER=off：不提醒（回退现状），但触顶仍有优雅出口。"""
    monkeypatch.setenv("AGENT_LOOP_REMINDER", "off")
    out = loop.run(consume_every=1)
    assert out["status"] == "blocked"
    assert "自动醒来" in out["final_response"]
    assert _reminder_texts(loop.payloads) == []
    assert loop.alarms                      # 续跑闹钟不受开关影响
