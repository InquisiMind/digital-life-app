"""人叫让路两刀（2026-12-07，14:06 排队实锤的根修）。

病灶链（日志实证）：人叫 perception_signal 在例行 wake 在飞时到达 →
master 非执行权走 knock-only 分支提前 return，抢占标记永不落（fire 只活在
执行权进程的注入路）→ worker 只能在调用边界软拾取，且回复调用还是标准档
high effort（quick 档只在 wake 出生武装过一次，早已消费）→ 人等满「在飞
调用剩余 + 高档思考」≈ 9.3s。

刀 1：抢占 fire 抽公共 helper ``_preempt_fire_if_listed``，knock 分支也落
跨进程标记（实例进程 _preempt_watch 0.2s 轮询拾取 → 断流重拼）。
``len(pending_events)==1`` 出生武装条件不动（zhp 12-02 拍板：多事件合批
唤醒的延迟本就是其调度语义，不抢占）。
刀 2：mid-session 拾取带 perception_signal 且投递成功 → 下一通调用回
quick 档（与 11-29「事件首轮不思考」同一意图：人叫的答复就是新一轮的第
一轮）。
"""
from __future__ import annotations

import pytest

from domain.lifecycle import events as ev_mod


@pytest.fixture(autouse=True)
def _clean_circuit_gate(monkeypatch):
    """账号熔断闸短路（真实配置读盘不进测试）。"""
    monkeypatch.setattr(
        "infrastructure.budget.circuit_breaker.is_tripped",
        lambda key: (False, {}),
    )


# ── 刀 1：抢占 fire 单一来源 ────────────────────────────────────────────────


def test_preempt_fire_in_process_registry(monkeypatch):
    """执行权进程注册表收得到 → 进程内 fire，不落标记。"""
    import domain.lifecycle.session_events as se

    fired: list[tuple] = []
    monkeypatch.setattr(
        "domain.lifecycle.response_policy.load_preempt_kinds",
        lambda iid: ["perception_signal"])
    monkeypatch.setattr(se, "fire_cancel",
                        lambda iid: fired.append(("ipc", iid)) or True)
    monkeypatch.setattr(se, "fire_cancel_cross_process",
                        lambda iid: fired.append(("mark", iid)) or True)
    ev_mod._preempt_fire_if_listed("iid", "perception_signal", 42)
    assert fired == [("ipc", "iid")]


def test_preempt_fire_cross_process_mark(monkeypatch):
    """注册表不可见（master）→ 落跨进程标记（watch 轮询拾取的材料）。"""
    import domain.lifecycle.session_events as se

    fired: list[tuple] = []
    monkeypatch.setattr(
        "domain.lifecycle.response_policy.load_preempt_kinds",
        lambda iid: ["perception_signal"])
    monkeypatch.setattr(se, "fire_cancel", lambda iid: False)
    monkeypatch.setattr(se, "fire_cancel_cross_process",
                        lambda iid: fired.append(("mark", iid)) or True)
    ev_mod._preempt_fire_if_listed("iid", "perception_signal", 42)
    assert fired == [("mark", "iid")]


def test_preempt_fire_kind_not_listed_noop(monkeypatch):
    """清单空（缺省）→ 纯软注入语义，fire 一个不发。"""
    import domain.lifecycle.session_events as se

    monkeypatch.setattr("domain.lifecycle.response_policy.load_preempt_kinds",
                        lambda iid: [])

    def _no_fire(*a, **k):
        raise AssertionError("清单外 kind 不应 fire")

    monkeypatch.setattr(se, "fire_cancel", _no_fire)
    monkeypatch.setattr(se, "fire_cancel_cross_process", _no_fire)
    ev_mod._preempt_fire_if_listed("iid", "message", 42)


def test_knock_branch_marks_preempt(monkeypatch):
    """刀 1 主链：master 非执行权 knock 分支也落抢占标记（14:06 根因修复锁）。"""
    import domain.lifecycle.session_events as se

    token = ev_mod.set_instance_context("iid-knock")
    try:
        monkeypatch.setattr(
            "domain.lifecycle.executor.is_wake_executor_for", lambda iid: False)
        monkeypatch.setattr(
            "domain.lifecycle.executor.knock_executor", lambda iid: True)
        monkeypatch.setattr(
            ev_mod, "_peek_single_event",
            lambda eid: {"event_id": eid, "kind": "perception_signal",
                         "payload": {}})
        monkeypatch.setattr(
            "domain.lifecycle.response_policy.load_preempt_kinds",
            lambda iid: ["perception_signal"])
        marked: list[str] = []
        monkeypatch.setattr(se, "fire_cancel", lambda iid: False)
        monkeypatch.setattr(se, "fire_cancel_cross_process",
                            lambda iid: marked.append(iid) or True)
        ev_mod._wake_or_inject(42)
        assert marked == ["iid-knock"]
    finally:
        ev_mod.reset_instance_context(token)


# ── 门铃化（2026-12-21 zhp：跨进程标记落完按铃，不再干等 0.2s 轮询）────────


def test_cross_process_mark_rings_the_doorbell(monkeypatch):
    """跨进程分支落完标记补一记敲门——执行进程即时醒，轮询降级成兜底。"""
    import domain.lifecycle.session_events as se

    knocked: list[str] = []
    monkeypatch.setattr(
        "domain.lifecycle.response_policy.load_preempt_kinds",
        lambda iid: ["perception_signal"])
    monkeypatch.setattr(se, "fire_cancel", lambda iid: False)
    monkeypatch.setattr(se, "fire_cancel_cross_process", lambda iid: True)
    monkeypatch.setattr("domain.lifecycle.executor.knock_executor",
                        lambda iid: knocked.append(iid) or True)
    ev_mod._preempt_fire_if_listed("iid-bell", "perception_signal", 42)
    assert knocked == ["iid-bell"]


def test_listed_kind_rings_in_process_arrival_listeners(monkeypatch):
    """进程内等待方（工具让路的等待）经到达门铃即醒——与是否有在飞 LLM 无关。"""
    import threading

    import domain.lifecycle.session_events as se

    monkeypatch.setattr(
        "domain.lifecycle.response_policy.load_preempt_kinds",
        lambda iid: ["perception_signal"])
    monkeypatch.setattr(se, "fire_cancel", lambda iid: False)
    monkeypatch.setattr(se, "fire_cancel_cross_process", lambda iid: True)
    bell = threading.Event()
    se.register_arrival_event("iid-ring", bell)
    try:
        ev_mod._preempt_fire_if_listed("iid-ring", "perception_signal", 42)
        assert bell.is_set()
    finally:
        se.unregister_arrival_event("iid-ring", bell)

    fresh = threading.Event()
    se.register_arrival_event("iid-ring", fresh)
    try:
        ev_mod._preempt_fire_if_listed("iid-ring", "timer", 43)   # 清单外：不响铃
        assert not fresh.is_set()
    finally:
        se.unregister_arrival_event("iid-ring", fresh)


def test_unlisted_kind_does_not_ring_the_doorbell(monkeypatch):
    import domain.lifecycle.session_events as se

    monkeypatch.setattr("domain.lifecycle.response_policy.load_preempt_kinds",
                        lambda iid: [])

    def _no_bell(*a, **k):
        raise AssertionError("清单外 kind 不应按铃")

    monkeypatch.setattr(se, "fire_cancel", _no_bell)
    monkeypatch.setattr(se, "fire_cancel_cross_process", _no_bell)
    monkeypatch.setattr("domain.lifecycle.executor.knock_executor", _no_bell)
    monkeypatch.setattr(se, "fire_arrival", _no_bell)
    ev_mod._preempt_fire_if_listed("iid", "message", 42)


# ── 刀 2：人叫拾取回速答档 ─────────────────────────────────────────────────


def _bare_agent():
    from infrastructure.ai.agent import AIAgent

    ag = object.__new__(AIAgent)
    ag.instance_id = "iid-p"
    ag.session_id = "sess-p"
    ag._injected_signal_event_ids = set()
    ag._first_call_depth_pending = ""
    ag._do_consume_events = lambda evs: []
    ag._consume_human_events = lambda summaries, messages: []
    return ag


class _FakeBus:
    def __init__(self, due):
        self._due = due

    def pop_due_events(self, limit=10, channel_prefix=""):
        return list(self._due)


def test_voice_pickup_arms_quick_depth(monkeypatch):
    """2026-12-29 zhp「思考模式调整为首轮快思考」：拾取武装回 quick——
    首轮速答先应声，后续调用回到人的基本档（2026-12-27 曾改 standard，
    12-29 撤回）。"""
    ag = _bare_agent()
    monkeypatch.setattr(
        ev_mod, "_event_bus",
        _FakeBus([{"event_id": 7, "kind": "perception_signal", "payload": {}}]))
    assert ag._inject_due_db_events([]) is True
    assert ag._first_call_depth_pending == "quick"


def test_message_pickup_keeps_depth(monkeypatch):
    """文字消息拾取不改档（12-02 合批语义 / 速答档只归人叫）。"""
    ag = _bare_agent()
    monkeypatch.setattr(
        ev_mod, "_event_bus",
        _FakeBus([{"event_id": 8, "kind": "message",
                   "payload": {"chat_id": "c1", "text": "hi"}}]))
    assert ag._inject_due_db_events([]) is True
    assert ag._first_call_depth_pending == ""


def test_voice_pickup_failed_delivery_no_quick(monkeypatch):
    """投递失败（待重试）→ 不武装（下一通调用还是例行工作，不该抢档）。"""
    ag = _bare_agent()
    monkeypatch.setattr(
        ev_mod, "_event_bus",
        _FakeBus([{"event_id": 9, "kind": "perception_signal", "payload": {}}]))
    ag._consume_human_events = lambda summaries, messages: list(summaries)
    assert ag._inject_due_db_events([]) is True
    assert ag._first_call_depth_pending == ""
