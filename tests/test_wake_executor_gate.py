"""唤醒执行权闸测试（004-lifecycle-single-executor 刀 1）。

矩阵：
- 非执行者进程（master 等）emit 后只敲门：不起唤醒线程、不 pop 队列、
  不做僵尸回滚——这些全是实例进程（唯一执行者）的职责。
- 执行者进程（实例 worker / legacy 单进程 / 服务 worker）行为不变。
"""

from __future__ import annotations

import pytest

import domain.lifecycle.events as events
from domain.lifecycle import executor


@pytest.fixture(autouse=True)
def _restore_executor_state():
    """每个用例后恢复执行权与敲门钩子的进程级状态，防跨用例泄漏。"""
    yield
    executor.set_wake_executor(False)
    executor.register_knock_hook(None)


def _call_wake_or_inject(monkeypatch, instance_id: str = "6f307170-test"):
    """在指定实例上下文里直接调 _wake_or_inject（绕过 emit 的 DB 写）。

    执行者路径的 _bg_wake 会改写 os.environ["DIGITAL_LIFE_INSTANCE_ID"]
    （真代码在线程里、进程即退出无需还原；测试同步跑必须还原，否则
    污染后续用例的实例路径解析——test-isolation-debt 同款坑）。
    """
    import os

    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    saved_iid = os.environ.get("DIGITAL_LIFE_INSTANCE_ID")
    token = events.set_instance_context(instance_id)
    # _bg_wake 还会写 config 层实例变量（真代码在线程里无需还原，测试同步
    # 跑必须两个身份变量都还原——只还原 env/事件层变量时 config 层泄漏，
    # 会把后续用例的信号池/路径解析带到错误实例）
    cfg_token = set_current_instance_id(instance_id)
    try:
        events._wake_or_inject(1)
    finally:
        events.reset_instance_context(token)
        reset_current_instance_id(cfg_token)
        if saved_iid is None:
            os.environ.pop("DIGITAL_LIFE_INSTANCE_ID", None)
        else:
            os.environ["DIGITAL_LIFE_INSTANCE_ID"] = saved_iid


def test_non_executor_knocks_and_never_wakes(monkeypatch):
    """非执行者：只敲门。不 pop、不起 wake 线程。"""
    executor.set_wake_executor(False)

    knocks: list[str] = []
    executor.register_knock_hook(lambda iid: knocks.append(iid))

    popped: list[int] = []
    monkeypatch.setattr(events, "pop_due_events", lambda limit=50: popped.append(limit) or [])

    woke: list[tuple] = []
    import domain.lifecycle.scheduler as scheduler

    monkeypatch.setattr(scheduler, "wake_digital_life", lambda *a, **k: woke.append((a, k)))

    _call_wake_or_inject(monkeypatch)

    assert knocks == ["6f307170-test"]
    assert popped == []  # 队列留给执行者进程，本进程绝不消费
    assert woke == []


def test_executor_dispatches_wake_as_before(monkeypatch):
    """执行者：照旧 pop 全部 due 并起后台唤醒（回归保护）。"""
    executor.set_wake_executor(True)

    knocks: list[str] = []
    executor.register_knock_hook(lambda iid: knocks.append(iid))

    # affair：BLOCKED → 走分支 4 批量唤醒
    import domain.orchestration.lifecycle_orchestration.bootstrap.runtime as boot
    import domain.lifecycle.affairs.runtime as affairs_rt

    class _Aff:
        status = "BLOCKED"

    monkeypatch.setattr(boot, "_find_life_affair", lambda: "affair-test-0001")
    monkeypatch.setattr(affairs_rt, "get_affair", lambda aid: _Aff())

    import domain.lifecycle.scheduler as scheduler

    monkeypatch.setattr(scheduler, "_is_wake_in_progress", lambda iid: False)
    monkeypatch.setattr(
        events, "pop_due_events", lambda limit=50: [{"event_id": 1, "kind": "message"}]
    )
    monkeypatch.setattr(events, "_storm_should_defer", lambda ev, ch: False)
    monkeypatch.setattr(events, "_choose_reason", lambda evs: "message")

    woke: list[tuple] = []
    monkeypatch.setattr(scheduler, "wake_digital_life", lambda *a, **k: woke.append((a, k)))

    # 后台线程改为同步执行，便于断言（events._wake_or_inject 在函数内
    # import threading，patch 真实 threading 模块）
    import threading

    class _SyncThread:
        def __init__(self, target=None, args=(), daemon=False, name=None):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(threading, "Thread", _SyncThread)

    _call_wake_or_inject(monkeypatch)

    assert len(woke) == 1
    assert knocks == []  # 执行者进程内不需要敲门


def test_knock_without_hook_returns_false():
    assert executor.knock_executor("x") is False


def test_knock_hook_exception_is_swallowed():
    calls: list[str] = []

    def _boom(iid: str):
        calls.append(iid)
        raise RuntimeError("signal route down")

    executor.register_knock_hook(_boom)
    # 敲门是有损通知：实现抛错不得穿透 emit 路径
    assert executor.knock_executor("y") is False
    assert calls == ["y"]


def test_gate_runs_before_zombie_rollback(monkeypatch):
    """非执行者 + RUNNING 僵尸场景：不做跨进程失明的回滚（11-02 事故根因）。

    master 看不到 worker 里活着的唤醒线程——回滚判定归实例进程的
    evaluate_wake_alive（基于落盘 turn 心跳）。非执行者只敲门。
    """
    executor.set_wake_executor(False)

    knocks: list[str] = []
    executor.register_knock_hook(lambda iid: knocks.append(iid))

    rollbacks: list[str] = []
    monkeypatch.setattr(
        scheduler_module := __import__(
            "domain.lifecycle.scheduler", fromlist=["_rollback_to_blocked"]
        ),
        "_rollback_to_blocked",
        lambda aid, reason="": rollbacks.append(aid),
    )

    _call_wake_or_inject(monkeypatch)

    assert knocks == ["6f307170-test"]
    assert rollbacks == []
