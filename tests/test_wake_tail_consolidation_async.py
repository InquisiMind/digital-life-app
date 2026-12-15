"""唤醒收尾的记忆巩固必须异步（2026-12-11「rest 之后新输入卡 30 秒」案）。

病理：consolidate_after_session 同步跑在 _wake_digital_life_inner_safe 的 finally 里，
那时唤醒锁还没放。它内部带一次模型裁判调用（认知评估，超时封顶 30s）和嵌入
索引——模型已经 rest，锁却被记忆整理占着，期间到达的语音事件要等放锁才被唤醒。
当日实测：36 轮唤醒 17 轮收尾 31s，语音事件逐条等了 12~30s。

锁的行为契约：
  - 派发立即返回，不等巩固（唤醒锁随收尾记账一起放掉）
  - 线程里看到的是派发时刻的上下文（实例/会话），之后收尾线程里的复位不影响它
  - 巩固失败只留在后台线程里，不外泄、不影响已结束的唤醒
  - 巩固之间串行（旧实现靠唤醒锁天然先后，这里换独立锁）
  - _wake_digital_life_inner_safe 的收尾里不再有同步调用
"""
from __future__ import annotations

import inspect
import threading
import time

import pytest

_CONS_PATH = "domain.memory.memory.summaries.consolidation_runtime.record_session_digest"


@pytest.fixture(autouse=True)
def _drain():
    yield
    from domain.lifecycle.scheduler import _wait_post_wake_consolidation

    _wait_post_wake_consolidation(5.0)


def test_spawn_returns_while_consolidation_still_running(monkeypatch):
    """派发立即返回：收尾线程（以及它手里的唤醒锁）不等巩固。"""
    from domain.lifecycle import scheduler as sched

    gate = threading.Event()
    started = threading.Event()
    seen: dict = {}

    def _slow_consolidation(session_db, session_id):
        seen["thread"] = threading.current_thread().name
        seen["args"] = (session_db, session_id)
        started.set()
        gate.wait(5)

    monkeypatch.setattr(_CONS_PATH, _slow_consolidation)

    t0 = time.monotonic()
    t = sched._spawn_post_wake_consolidation("sdb", "tx_tail_1")
    elapsed = time.monotonic() - t0

    assert started.wait(2), "后台线程没起来"
    assert elapsed < 0.5, "派发必须立即返回，不等巩固跑完"
    assert t.is_alive(), "巩固还在跑（被闸住），派发方早已返回"
    assert seen["thread"] == "wake-consolidation"
    assert seen["thread"] != threading.current_thread().name

    gate.set()
    t.join(5)
    assert not t.is_alive()
    assert seen["args"] == ("sdb", "tx_tail_1")


def test_consolidation_sees_dispatch_time_context(monkeypatch):
    """线程里的实例/会话上下文 = 派发时刻的那份；收尾线程之后的复位不影响它。"""
    from domain.lifecycle import scheduler as sched
    from infrastructure.config import (
        current_instance_id,
        get_current_session_id,
        reset_current_instance_id,
        reset_current_session_id,
        set_current_instance_id,
        set_current_session_id,
    )

    seen: dict = {}

    def _cons(session_db, session_id):
        gate = threading.Event()  # 由测试主线程在外面放行
        seen["gate"] = gate
        seen["session"] = get_current_session_id()
        seen["instance"] = current_instance_id()
        gate.wait(5)

    monkeypatch.setattr(_CONS_PATH, _cons)

    inst_tok = set_current_instance_id("iid-tail-ctx")
    sess_tok = set_current_session_id("tx_ctx_1")
    try:
        sched._spawn_post_wake_consolidation(None, "tx_ctx_1")
        for _ in range(100):
            if "gate" in seen:
                break
            time.sleep(0.01)
        assert "gate" in seen, "后台线程没起来"
        # 模拟收尾线程在派发之后复位会话上下文（finally 末尾的 reset_current_session_id）
        reset_current_session_id(sess_tok)
        sess_tok = set_current_session_id("tx_later")
        seen["gate"].set()
        sched._wait_post_wake_consolidation(5)
    finally:
        reset_current_session_id(sess_tok)
        reset_current_instance_id(inst_tok)

    assert seen["session"] == "tx_ctx_1", "线程里的会话上下文必须是派发时刻的值"
    assert seen["instance"] == "iid-tail-ctx"


def test_consolidation_failure_is_contained(monkeypatch):
    """巩固抛错只留在后台线程：不触发 threading.excepthook，派发方无感。"""
    from domain.lifecycle import scheduler as sched

    hooks: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: hooks.append(args))

    def _boom(session_db, session_id):
        raise RuntimeError("cognition judge exploded")

    monkeypatch.setattr(_CONS_PATH, _boom)

    t = sched._spawn_post_wake_consolidation("sdb", "tx_boom")
    t.join(5)

    assert not t.is_alive()
    assert hooks == []


def test_consolidations_run_one_at_a_time(monkeypatch):
    """两轮收尾先后脚结束：巩固串行，第二个不与第一个并行。"""
    from domain.lifecycle import scheduler as sched

    order: list = []
    first_started = threading.Event()
    first_gate = threading.Event()

    def _cons(session_db, session_id):
        order.append(f"start:{session_id}")
        if session_id == "tx_a":
            first_started.set()
            first_gate.wait(5)
        order.append(f"end:{session_id}")

    monkeypatch.setattr(_CONS_PATH, _cons)

    ta = sched._spawn_post_wake_consolidation(None, "tx_a")
    assert first_started.wait(2)
    tb = sched._spawn_post_wake_consolidation(None, "tx_b")
    time.sleep(0.2)
    assert order == ["start:tx_a"], "第二个巩固不得与第一个并行"

    first_gate.set()
    ta.join(5)
    tb.join(5)
    assert order == ["start:tx_a", "end:tx_a", "start:tx_b", "end:tx_b"]


def test_wake_tail_no_longer_calls_consolidation_synchronously():
    """收尾里不得再同步调用记忆回顾/巩固：那是占着唤醒锁跑模型调用的病根。

    2026-12-11 定时回顾起：收尾只派发记账（record_session_digest，无模型调用）；
    模型回顾（认知裁判 + 段叙事/笔记）归实例进程的 review daemon。
    """
    from domain.lifecycle import scheduler as sched

    tail = inspect.getsource(sched._wake_digital_life_inner_safe)
    assert "_spawn_post_wake_consolidation(_session_db, session_id)" in tail
    assert "consolidate_after_session(" not in tail, \
        "收尾里不得同步调用记忆巩固（模型 rest 后锁仍被占，新输入要等它跑完）"

    # scheduler 里只有后台派发这一个函数引用收尾记账入口；
    # 它也不再引用 consolidate_after_session（那是兼容入口，产线不调）。
    callers = [
        name for name, obj in vars(sched).items()
        if callable(obj) and hasattr(obj, "__code__")
        and "record_session_digest" in obj.__code__.co_names
    ]
    assert callers == ["_spawn_post_wake_consolidation"]
    legacy = [
        name for name, obj in vars(sched).items()
        if callable(obj) and hasattr(obj, "__code__")
        and "consolidate_after_session" in obj.__code__.co_names
    ]
    assert legacy == [], f"产线调度器不该再引用兼容入口 consolidate_after_session：{legacy}"

    # 调用链 wake_digital_life → _wake_digital_life_inner → _wake_digital_life_inner_safe：
    # 唤醒锁由最外层持有，收尾函数返回之后才放
    outer = inspect.getsource(sched.wake_digital_life)
    assert "_wake_digital_life_inner(" in outer and "inst_lock.release()" in outer
    chain = outer + inspect.getsource(sched._wake_digital_life_inner)
    assert "_wake_digital_life_inner_safe(" in chain
