"""tool_result 事件契约（spec 008 慢工具让路）：后台工具的结局怎么回到 TA 手里。

钉住的事（contracts/tool-result-event.md）：
- 事件在基座注册，防抖窗口为 0——两个任务两个结局，绝不合并；
- 订阅闸永远放行：结局是 TA 自己工具行为的收尾，被闸拦下 = 结果永远回不来；
- 发出去能入队、能被本实例取到（隔离的临时数据根里走真库）；
- 会话中途送达的文案带 `[#<eid> ·` 头——投递去重按它计数；
- 两层文案（事件层 wake_prompt / 提示层 note）同源且不漏裸占位符。
"""
from __future__ import annotations

import pytest

from domain.lifecycle import events as ev
from domain.lifecycle.event_registry import (
    _register_all,
    get_event_type,
    validate_event_type,
)
from infrastructure.ai import tool_jobs
from infrastructure.ai.agent import _render_signal_message
from infrastructure.ai.session_db import SessionDB

IID = "t-tool-result"


def _payload(**over) -> dict:
    base = {
        "job_id": "tj_x", "tool": "terminal", "tool_call_id": "call_x", "session_id": "s1",
        "started_at": 1_700_000_000.0, "status": "ok", "result": "合计 42 行",
    }
    base.update(over)
    return tool_jobs.build_payload(**base)


def _ev(eid: int = 42, **over) -> dict:
    return {"event_id": eid, "kind": "tool_result", "payload": _payload(**over)}


# ── 注册与闸门 ────────────────────────────────────────────────────────


def test_registered_as_a_base_event_type():
    _register_all()
    assert validate_event_type("tool_result", raise_on_unknown=True) is True
    et = get_event_type("tool_result")
    assert et is not None
    assert et.display_name == "后台工具结果"
    assert et.module == "base"
    assert et.priority == 6
    assert str(et.trigger_type).endswith("SYSTEM")
    assert et.consumption_policy == "on_trigger"
    assert et.merge_policy == "latest"
    assert et.debounce_window_s == (0, 0)          # 结局绝不合并


def test_template_only_uses_precomputed_display_fields():
    """模板只排版生产者算好的展示字段；结果原文 {result} 不进模板（截断/落文件在 result_block 里交代）。"""
    et = get_event_type("tool_result")
    assert et is not None
    for field in ("tool", "tool_call_id", "status_label", "when_block", "result_block"):
        assert "{" + field + "}" in et.prompt_template
    assert "{result}" not in et.prompt_template
    assert "不是新任务" in et.note_template


def test_never_debounced():
    _register_all()
    assert ev._apply_debounce("tool_result", _payload(), None) is None


def test_always_passes_the_subscription_gate(tmp_path, monkeypatch):
    """实例把非消息事件全停（subscribed: []）也拦不住结局；对照：普通事件照拦。"""
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    cfg = tmp_path / "apps" / IID / "config" / "event_subscriptions.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("subscribed: []\n", encoding="utf-8")
    assert "tool_result" in ev._ALWAYS_PASSTHROUGH_KINDS
    assert ev.instance_subscribes("tool_result", IID) is True
    assert ev.instance_subscribes("initiative", IID) is False


def test_agent_treats_it_as_a_signal_to_inject_mid_session():
    import infrastructure.ai.agent as agent_mod

    assert "tool_result" in agent_mod._AUTO_CONSUME_SIGNAL_KINDS


def test_not_hidden_at_the_factory():
    """出厂禁用清单里不许出现它——禁用 = emit 即丢弃，结局永远回不来。"""
    assert "tool_result" not in ev._hidden_kinds()


# ── 入队与取出（隔离的临时数据根，走真库）─────────────────────────────


@pytest.fixture
def bus(tmp_path, monkeypatch):
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)
    from domain.lifecycle.affairs import runtime

    saved = runtime._db_path_hook
    runtime.configure_runtime_hooks(db_path=tmp_path / "state.db")
    runtime.init_db()
    token = ev.set_instance_context(IID)
    try:
        yield tmp_path
    finally:
        ev.reset_instance_context(token)
        runtime._db_path_hook = saved          # 不把临时库漏给后面的测试


def test_emit_lands_and_this_instance_can_take_it(bus):
    eid = ev.emit_event("tool_result", _payload())
    assert isinstance(eid, int) and eid > 0
    taken = ev.pop_due_events()
    assert [e["event_id"] for e in taken] == [eid]
    assert taken[0]["kind"] == "tool_result"
    assert taken[0]["payload"]["result"] == "合计 42 行"      # 取出时 payload 已解析成字典
    assert taken[0]["channel"] == f"instance:{IID}"


def test_two_results_are_two_events(bus):
    first = ev.emit_event("tool_result", _payload(job_id="tj_a"))
    second = ev.emit_event("tool_result", _payload(job_id="tj_b"))
    assert first != second
    assert [e["event_id"] for e in ev.pop_due_events()] == [first, second]


def test_other_instances_cannot_take_it(bus):
    """多实例隔离：结局只落在本实例通道，别的实例取不到。"""
    ev.emit_event("tool_result", _payload())
    token = ev.set_instance_context("someone-else")
    try:
        assert ev.pop_due_events() == []
    finally:
        ev.reset_instance_context(token)


def test_subscription_gate_cannot_drop_it_at_emit(bus):
    cfg = bus / "apps" / IID / "config" / "event_subscriptions.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("subscribed: []\n", encoding="utf-8")
    assert ev.emit_event("tool_result", _payload()) > 0
    assert ev.emit_event("initiative", {"hours_idle": 1}) == 0     # 对照


# ── 送达文案 ──────────────────────────────────────────────────────────


def test_mid_session_message_has_the_dedupe_header():
    text = _render_signal_message(_ev(eid=42))
    assert text.startswith("[#42 · 后台工具结果 - 会话中途送达]\n")
    assert text.startswith("[#42 ·")                 # count_event_deliveries 按这个前缀数
    body = text.split("\n", 1)[1]
    assert body.startswith("🔧 后台工具有了结局")
    assert "terminal（调用标识：call_x）" in body and "合计 42 行" in body
    assert "新消息" not in body and "已读" not in body   # 不是「有人发消息」那一套


def test_delivered_result_is_counted_for_dedupe(tmp_path):
    """同一个结局只送一次：已投递过就在会话库里留下可数的痕迹。"""
    db = SessionDB(tmp_path / "state.db")
    text = _render_signal_message(_ev(eid=42))
    assert db.count_event_deliveries("s1", 42) == 0
    db.append_message("s1", "user", text, tool_name="wake_signal")
    assert db.count_event_deliveries("s1", 42) == 1
    assert db.count_event_deliveries("s1", 43) == 0


def test_wake_prompt_and_note_come_from_the_same_event():
    from domain.lifecycle.heartbeat import build_wake_prompt

    ap, _ref, covered, note = build_wake_prompt("tool_result", pending_events=[_ev(eid=7)])
    assert covered == [7]
    assert "🔧 后台工具有了结局" in ap and "合计 42 行" in ap
    assert "不是新任务" not in ap                 # 引导不进落历史的事件层
    assert "不是新任务" in note and "先回应主人" in note


@pytest.mark.parametrize("payload", [
    _payload(),
    _payload(status="timeout"),
    _payload(status="interrupted", result=None),
    {"job_id": "tj_x"},                           # 缺字段：SafeFormatter 渲染空串
    {},
])
def test_both_layers_render_without_bare_placeholders(payload):
    from domain.lifecycle.heartbeat import render_event_facts, render_event_note

    ev1 = {"event_id": 1, "kind": "tool_result", "payload": payload}
    for text in (render_event_facts("tool_result", [ev1]), render_event_note("tool_result", [ev1])):
        assert "{" not in text and "}" not in text


def test_event_list_title_is_the_one_line_reason():
    """清单一行展示用 payload.reason（「xx 执行完毕（成功）」），不是结果原文。"""
    from domain.lifecycle.heartbeat import _event_title

    assert _event_title(_ev()) == "terminal 执行完毕（成功）"


def test_timeout_and_interrupted_wording():
    timeout = _render_signal_message(_ev(status="timeout", result=None, max_runtime_s=30))
    assert "超时未结束" in timeout and "没有结果" in timeout and "30 秒" in timeout
    interrupted = _render_signal_message(_ev(status="interrupted", result=None))
    assert "被重启打断" in interrupted and "没有结果" in interrupted
